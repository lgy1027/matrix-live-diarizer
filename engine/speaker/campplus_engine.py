"""CamPlus 声纹引擎

模型: damo/speech_campplus_sv_zh-cn_16k-common
EER: 0.65% (VoxCeleb)
"""
import numpy as np
import time
import logging
from collections import defaultdict
from typing import Optional

from engine.speaker.base_engine import BaseSpeakerEngine

logger = logging.getLogger("Matrix_Speaker")


class CamPlusEngine(BaseSpeakerEngine):
    """CamPlus 声纹引擎 - 继承基类
    
    优化策略：
    1. 短音频处理：不足2秒的音频标记为"临时说话人"
    2. 延迟注册：需要多个样本确认新说话人
    3. 智能合并：相似度高的临时说话人自动合并
    """
    
    # 短于这个时长的音频跳过声纹匹配,标 Spk_unknown。用户短促回复
    # "嗯/对/好"(0.1-0.3s)cosine 距离波动大、易误合;CamPlus 训练在
    # 4-10s 段,0.3s 以下 embedding 无意义。
    MIN_USABLE_DURATION = 0.3

    # 短于这个时长的段(<SHORT_SEGMENT_DURATION)走更宽容阈值,
    # 让短段能合并到现有 Spk(避免空库期碎片)。>= 此值视为 reliable 走正常阈值。
    SHORT_SEGMENT_DURATION = 0.5

    @staticmethod
    def _classify_segment_duration(audio_duration: float) -> str:
        """纯函数(供测试):根据 audio_duration 分类声纹匹配策略

        Returns:
            "skip":  audio_duration < MIN_USABLE_DURATION — 直接返 "Spk_unknown"
            "short": MIN_USABLE ≤ audio_duration < SHORT_SEGMENT — 走宽松阈值
            "reliable": audio_duration ≥ SHORT_SEGMENT — 走正常阈值
        """
        if audio_duration < CamPlusEngine.MIN_USABLE_DURATION:
            return "skip"
        if audio_duration < CamPlusEngine.SHORT_SEGMENT_DURATION:
            return "short"
        return "reliable"

    def __init__(self):
        self._init_modelscope_runtime(
            engine_key="campplus",
            model_id="damo/speech_campplus_sv_zh-cn_16k-common",
            local_subdir="camplus",
            collection_name="speaker_fingerprints",
            engine_name="CamPlus",
        )
        self.pending_speakers = defaultdict(list)
        self.PENDING_THRESHOLD = 3

    @property
    def _model_name(self) -> str:
        return "CamPlus"

    def extract_feat(self, audio_data: np.ndarray):
        return self._extract_modelscope_feat(audio_data)

    def _check_pending_speakers(self, emb: np.ndarray, client_id: str) -> Optional[str]:
        """检查临时说话人缓存，看是否匹配已有的临时说话人"""
        if client_id not in self.pending_speakers:
            return None

        pending_list = self.pending_speakers[client_id]

        for i, (pending_emb, pending_dur, spk_id, count, pending_name) in enumerate(pending_list):
            similarity = np.dot(emb, pending_emb)
            distance = 1 - similarity

            if distance < 0.40:
                new_count = count + 1
                new_emb = (pending_emb * count + emb) / new_count
                new_emb = new_emb / (np.linalg.norm(new_emb) + 1e-6)

                # 保留最早累积段的时长，避免丢失可靠性信息
                pending_list[i] = (new_emb, pending_dur, spk_id, new_count, pending_name)

                if new_count >= self.PENDING_THRESHOLD:
                    self.collection.add(
                        ids=[spk_id],
                        embeddings=[new_emb.tolist()],
                        metadatas=[{"session_id": client_id, "count": new_count, "last_update": time.time(), "confirmed": True}]
                    )
                    logger.info(f"[CONFIRMED] {spk_id} (samples={new_count})")
                    pending_list.pop(i)
                    return spk_id

                logger.debug(f"[PENDING MATCH] {spk_id} (samples={new_count}/{self.PENDING_THRESHOLD})")
                return spk_id

        return None

    def compare_and_identify(
        self,
        current_emb,
        client_id: str,
        audio_duration: float = 0,
        use_buffer: bool = True,
        default_name: str | None = None,
    ) -> tuple[str, float]:
        """说话人匹配与识别 - 优化版

        Args:
            current_emb: 当前声纹特征
            client_id: 客户端ID
            audio_duration: 音频时长（秒），用于判断可靠性
            use_buffer: 是否使用滑动窗口平滑。
                - True (默认): 实时流场景，同一 client 持续说话，buffer 平滑抖动
                - False: 文件上传场景，每次上传是独立 speaker 查询，buffer 残留会污染

        Returns:
            tuple[str, float]: (说话人ID, 置信度 0.0-1.0)
                - 短段(<MIN_USABLE_DURATION) → ("Spk_unknown", 0.0)
                - embedding=None → ("Spk_unknown", 0.0)
                - 命中已有 Spk(高/边缘阈值) → (spk_id, 1.0 - best_dist)
                - 新建 Spk → (new_id, 1.0 - best_dist)  (新 Spk 通常置信度较低)
        """
        if current_emb is None:
            # 返回 Spk_unknown 而非 "Unknown":符合 ^Spk_ 格式,和下游
            # speaker_id 校验 pattern、默认值保持一致。
            return "Spk_unknown", 0.0

        # 段时长分类用纯函数,便于测试和复用
        segment_class = self._classify_segment_duration(audio_duration)
        if segment_class == "skip":
            return "Spk_unknown", 0.0
        is_short_segment = (segment_class == "short")
        is_reliable = (segment_class == "reliable")

        # 阈值: 距离越小越相似
        # 收紧 LOW 以减少误合，放宽 HIGH 以容忍短片段，并增加缓冲区间。
        LOW_THRESHOLD = 0.50      # 高置信度(原 0.40,收紧避免误合)
        HIGH_THRESHOLD = 0.60     # 边缘区域(原 0.50,放宽容错短段)
        # 短段(0.3-0.5s)用更宽松阈值
        if is_short_segment:
            LOW_THRESHOLD = 0.65
            HIGH_THRESHOLD = 0.75
        MIN_SAMPLES_FOR_EDGE = 2  # 降低边缘匹配样本要求

        # 新 Spk grace period:阈值放宽 0.08。空库期短段 cosine 波动
        # 0.05-0.10 是常态,太严会把同一个人的短段误判成新说话人。
        GRACE_PERIOD_SAMPLES = 3
        GRACE_THRESHOLD_BOOST = 0.08

        # 实时流：用滑动窗口平滑（抖动场景）
        # 文件上传：直接用当前 embedding（避免 buffer 跨文件污染）
        if use_buffer:
            smoothed_emb = self.get_smoothed_embedding(current_emb, client_id)
        else:
            smoothed_emb = current_emb
        emb_list = smoothed_emb.tolist()

        pending_spk = self._check_pending_speakers(smoothed_emb, client_id)
        if pending_spk:
            # pending 命中:置信度尚未"确认"(样本累积中),用 0.5 中性值
            return pending_spk, 0.5

        results = self.query_session_candidates(
            emb_list,
            client_id,
            n_results=3,
        )

        if results['distances'] and len(results['distances'][0]) > 0:
            best_dist = results['distances'][0][0]
            best_id = results['ids'][0][0]
            best_meta = results['metadatas'][0][0]
            best_count = best_meta.get("count", 1)

            low_thresh = LOW_THRESHOLD if is_reliable else LOW_THRESHOLD + 0.10
            high_thresh = HIGH_THRESHOLD if is_reliable else HIGH_THRESHOLD + 0.10

            # 最佳候选是样本数 < 3 的新 Spk 时,再放宽 high 阈值,给新
            # 声纹一段"软启动"窗口,让后续短段/失真样本能合并进来。
            if best_count < GRACE_PERIOD_SAMPLES:
                high_thresh += GRACE_THRESHOLD_BOOST
                logger.debug(
                    f"[GRACE] {best_id} samples={best_count}, high_thresh 放宽到 {high_thresh:.2f}"
                )

            logger.debug(f"[MATCH] Dist={best_dist:.4f}, Best={best_id}, Count={best_count}, Reliable={is_reliable}")

            if best_dist < low_thresh:
                # 防漂移:已积累足够样本(>= 10)后,锁定均值不再更新,
                # 避免长会议中被边缘样本推离早期聚类中心
                if best_count < 10:
                    self._update_cluster_embedding(
                        best_id, best_meta, client_id, best_count, smoothed_emb,
                        max_weight=0.15, scale=1.5,
                    )
                    state = "updated"
                else:
                    self.collection.update(
                        ids=[best_id],
                        metadatas=[self.cluster_metadata(best_meta, client_id, best_count + 1)],
                    )
                    state = "locked"
                logger.info(f"[MATCHED] {best_id} (sim: {1-best_dist:.0%}, samples={best_count+1}, {state})")
                return best_id, float(max(0.0, min(1.0, 1 - best_dist)))
            
            # 边缘匹配：仅对短/弱片段(not is_reliable)或冷启动期(best_count < 5)放宽，
            # 防止清晰的新说话人(is_reliable=True)被已锁定的旧说话人强行吸合
            allow_edge = (not is_reliable) or best_count < 5
            if allow_edge and best_dist < high_thresh and best_count >= MIN_SAMPLES_FOR_EDGE:
                self._update_cluster_embedding(
                    best_id, best_meta, client_id, best_count, smoothed_emb,
                    max_weight=0.10, scale=1.0,
                )
                logger.info(f"[EDGE OK] {best_id} (sim: {1-best_dist:.0%}, samples={best_count+1})")
                return best_id, float(max(0.0, min(1.0, 1 - best_dist)))
            
            for i in range(1, min(3, len(results['distances'][0]))):
                dist = results['distances'][0][i]
                spk_id = results['ids'][0][i]
                meta = results['metadatas'][0][i]
                count = meta.get("count", 1)
                
                if ((not is_reliable) or count < 5) and dist < high_thresh and count >= MIN_SAMPLES_FOR_EDGE:
                    self._update_cluster_embedding(
                        spk_id, meta, client_id, count, smoothed_emb,
                        max_weight=0.10, scale=1.0,
                    )
                    logger.info(f"[ALT MATCH] {spk_id} (sim: {1-dist:.0%}, samples={count+1})")
                    return spk_id, float(max(0.0, min(1.0, 1 - dist)))
            
            if best_dist < high_thresh:
                logger.debug(f"[EDGE?] Dist={best_dist:.4f} 样本不足({best_count}<{MIN_SAMPLES_FOR_EDGE})")
            else:
                logger.debug(f"[NEW?] Dist={best_dist:.4f}")
        else:
            # 空 DB / 无候选 → 新建 Spk 路径,后续 return 用 best_dist=None 兜底
            best_dist = None

        # new_id 用 uuid hex 8 字符:短且唯一,不泄漏 client_id
        import uuid as _uuid
        new_id = f"Spk_{_uuid.uuid4().hex[:8]}"
        display_name = default_name or new_id

        if is_reliable:
            self.collection.add(
                ids=[new_id],
                embeddings=[emb_list],
                metadatas=[{
                    "session_id": client_id,
                    "count": 1,
                    "last_update": time.time(),
                    "confirmed": True,
                    "name": display_name,
                }],
            )
            logger.info(f"[NEW SPEAKER] {new_id} name={display_name!r} (reliable, {audio_duration:.1f}s)")
        else:
            # 不可靠样本：放入待确认缓存(元组带 name,溢出注册时用其自身名而非当前新 speaker 名)
            self.pending_speakers[client_id].append((smoothed_emb, audio_duration, new_id, 1, display_name))
            logger.info(f"[PENDING] {new_id} name={display_name!r} (unreliable, {audio_duration:.1f}s, need {self.PENDING_THRESHOLD} samples)")

            if len(self.pending_speakers[client_id]) > 5:
                old_emb, _, old_id, old_count, old_name = self.pending_speakers[client_id].pop(0)
                self.collection.add(
                    ids=[old_id],
                    embeddings=[old_emb.tolist()],
                    metadatas=[{
                        "session_id": client_id,
                        "count": old_count,
                        "last_update": time.time(),
                        "confirmed": False,
                        "name": old_name,
                    }],
                )
                logger.info(f"[FORCE REGISTER] {old_id} name={old_name!r} (pending overflow)")

        # 新建 Spk 时的置信度:有候选时返 (1 - best_dist) 反映"与最近候选的相似度"
        # 无候选(空 DB)时返 0.0;前端可据此判断"是否值得展示给用户看"
        new_speaker_score = float(max(0.0, min(1.0, 1 - best_dist))) if best_dist is not None else 0.0
        return new_id, new_speaker_score
