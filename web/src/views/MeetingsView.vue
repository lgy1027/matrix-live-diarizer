<script setup lang="ts">
import { computed,onMounted,ref } from 'vue'
import { useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { cancelJob,deleteMeeting,listJobs,listMeetings,retryJob,searchMeetings,type Job,type Meeting } from '../api/product'
import { fmtDate,fmtClock } from '../utils/format'
import { useDialog } from '../composables/useDialog'
import { usePolling } from '../composables/usePolling'
import { useJobEvents } from '../composables/useJobEvents'

const router=useRouter(),{t}=useI18n(),dialog=useDialog()
const items=ref<Meeting[]>([]),jobs=ref<Job[]>([]),q=ref(''),hits=ref<Array<{segment_id:number;meeting_id:string;meeting_title:string;text:string}>>([]),loading=ref(true),searching=ref(false),error=ref(''),acting=ref('')
const filterMode=ref<'all'|'live'|'upload'|'processing'>('all'),selectedIds=ref(new Set<string>())
const filteredItems=computed(()=>{if(filterMode.value==='live')return items.value.filter(m=>m.source==='live');if(filterMode.value==='upload')return items.value.filter(m=>m.source==='upload');if(filterMode.value==='processing')return items.value.filter(m=>m.status==='processing');return items.value})
const hasQuery=computed(()=>Boolean(q.value.trim()))
function stageLabel(stage?:string){if(!stage)return '';const key=`product.job.stage.${stage}`;const tr=t(key);return tr===key?stage:tr}
function toggleSelect(id:string){const next=new Set(selectedIds.value);next.has(id)?next.delete(id):next.add(id);selectedIds.value=next}
async function batchDelete(){const count=selectedIds.value.size;if(!count)return;const ok=await dialog.showConfirm({title:t('product.meetings.deleteTitle'),message:t('product.meetings.batchDeleteConfirm',{count}),confirmText:t('product.meetings.batchDelete'),cancelText:t('btn.cancel'),danger:true});if(!ok)return;acting.value='batch';try{await Promise.all([...selectedIds.value].map(id=>deleteMeeting(id)));selectedIds.value=new Set();await load(true)}finally{acting.value=''}}
// listJobs 返回按 created_at DESC 排序，优先保留活跃或最新一条 job
const jobMap=computed(()=>{const map=new Map<string,Job>();for(const job of jobs.value){const cur=map.get(job.meeting_id);if(!cur||(['queued','running'].includes(job.status)&&!['queued','running'].includes(cur.status)))map.set(job.meeting_id,job)}return map})
let lastSignature=''
function hasActiveProcessing():boolean{
  return items.value.some(m=>m.status==='processing')||jobs.value.some(j=>['queued','running'].includes(j.status))
}
const polling=usePolling(async()=>{
  const prev=lastSignature
  await load(true)
  return lastSignature!==prev
})
const events=useJobEvents((ev)=>{
  const target=jobs.value.find(j=>j.id===ev.job_id)
  if(!target||['completed','failed','cancelled'].includes(ev.status||'')){
    void load(true)
    return
  }
  if(ev.status)target.status=ev.status
  if(ev.stage)target.stage=ev.stage
  if(typeof ev.progress==='number')target.progress=ev.progress
},()=>{if(hasActiveProcessing())polling.start()})
async function load(silent=false){if(!silent)loading.value=true;try{const [meetings,resultJobs]=await Promise.all([listMeetings(),listJobs()]);lastSignature=JSON.stringify(resultJobs.items.map(j=>[j.id,j.status,j.stage,j.progress,j.chunk_completed]));items.value=meetings.items;jobs.value=resultJobs.items;error.value=''}catch(e){error.value=e instanceof Error?e.message:String(e)}finally{loading.value=false;if(hasActiveProcessing()){events.start()}else{events.stop();polling.stop()}}}
async function search(){if(!q.value.trim()){hits.value=[];return}searching.value=true;try{hits.value=(await searchMeetings(q.value.trim())).hits}finally{searching.value=false}}
function clearSearch(){q.value='';hits.value=[]}
async function remove(m:Meeting){const ok=await dialog.showConfirm({title:t('product.meetings.deleteTitle'),message:t('product.meetings.deleteConfirm',{title:m.title}),confirmText:t('product.meetings.delete'),cancelText:t('btn.cancel'),danger:true});if(!ok)return;await deleteMeeting(m.id);await load()}
async function actJob(job:Job){acting.value=job.id;try{job.status==='failed'||job.status==='cancelled'?await retryJob(job.id):await cancelJob(job.id);polling.resetBackoff();await load(true)}finally{acting.value=''}}
onMounted(()=>{void load()})
</script>
<template><section class="product-page"><div class="page-head"><div><div class="eyebrow">{{t('product.meetings.eyebrow')}}</div><h1>{{t('product.meetings.title')}}</h1><p>{{t('product.meetings.lead')}}</p></div><button class="primary-action" @click="router.push({name:'home'})">＋ {{t('product.meetings.new')}}</button></div>
  <form class="searchbox" role="search" @submit.prevent="search"><input v-model="q" :aria-label="t('product.meetings.searchPlaceholder')" :placeholder="t('product.meetings.searchPlaceholder')"><button v-if="hasQuery" type="button" class="clear" :aria-label="t('product.meetings.clearSearch')" @click="clearSearch">×</button><button class="search" :disabled="searching">{{searching?t('product.meetings.searching'):t('product.meetings.search')}}</button></form>
  <div v-if="hasQuery && !searching" class="search-summary">{{t('product.meetings.results',{count:hits.length})}}</div>
  <div v-if="hits.length" class="results"><button v-for="h in hits" :key="`${h.meeting_id}-${h.segment_id}`" @click="router.push({name:'meeting-detail',params:{id:h.meeting_id},query:{segment:h.segment_id}})"><b>{{h.meeting_title}}</b><span>{{h.text}}</span><i>→</i></button></div>
  <div v-if="!loading&&items.length" class="filter-bar">
    <div class="filter-chips">
      <button type="button" :class="{active:filterMode==='all'}" @click="filterMode='all'">{{t('product.meetings.filterAll')}}</button>
      <button type="button" :class="{active:filterMode==='live'}" @click="filterMode='live'">{{t('product.meetings.filterLive')}}</button>
      <button type="button" :class="{active:filterMode==='upload'}" @click="filterMode='upload'">{{t('product.meetings.filterUpload')}}</button>
      <button type="button" :class="{active:filterMode==='processing'}" @click="filterMode='processing'">{{t('product.meetings.filterProcessing')}}</button>
    </div>
    <div v-if="selectedIds.size" class="batch-bar">
      <span>{{t('product.meetings.selectedCount',{count:selectedIds.size})}}</span>
      <button type="button" class="danger" :disabled="acting==='batch'" @click="batchDelete">{{t('product.meetings.batchDelete')}}</button>
      <button type="button" @click="selectedIds=new Set()">{{t('product.meetings.clearSelection')}}</button>
    </div>
  </div>
  <div v-if="loading" class="state-card">{{t('common.loading')}}</div><div v-else-if="error" class="state-card error" role="alert"><b>{{t('product.common.loadFailed')}}</b><span>{{error}}</span><button @click="load()">{{t('product.common.retry')}}</button></div>
  <div v-else class="meeting-list"><article v-for="m in filteredItems" :key="m.id" :class="{selected:selectedIds.has(m.id)}" tabindex="0" @click="router.push({name:'meeting-detail',params:{id:m.id}})" @keydown.enter="router.push({name:'meeting-detail',params:{id:m.id}})"><input type="checkbox" class="sel-box" :checked="selectedIds.has(m.id)" :aria-label="m.title" @click.stop="toggleSelect(m.id)"><div class="status" :class="m.status">{{t(`product.meeting.status.${m.status}`)}}</div><div class="meeting-copy"><h3>{{m.title}}</h3><p>{{t(`product.meeting.source.${m.source}`)}} · {{fmtClock(m.duration_sec||0)}} · {{fmtDate(m.created_at)}}</p><div v-if="jobMap.get(m.id)&&['queued','running'].includes(jobMap.get(m.id)!.status)" class="processing-row"><div><i :style="{width:`${jobMap.get(m.id)!.progress}%`}"/></div><span>{{stageLabel(jobMap.get(m.id)!.stage)}} · {{jobMap.get(m.id)!.progress}}%</span><button :disabled="acting===jobMap.get(m.id)!.id" @click.stop="actJob(jobMap.get(m.id)!)">{{t('product.tasks.cancel')}}</button></div><div v-else-if="jobMap.get(m.id)&&['failed','cancelled'].includes(jobMap.get(m.id)!.status)" class="processing-row failed"><span>{{jobMap.get(m.id)!.error_message||t(`product.job.${jobMap.get(m.id)!.status}`)}}</span><button :disabled="acting===jobMap.get(m.id)!.id" @click.stop="actJob(jobMap.get(m.id)!)">{{t('product.tasks.retry')}}</button></div><small v-if="m.error_message&&!jobMap.get(m.id)">{{m.error_message}}</small></div><span class="open">→</span><button class="delete" :aria-label="t('product.meetings.delete')" @click.stop="remove(m)">{{t('product.meetings.delete')}}</button></article><div v-if="!filteredItems.length" class="state-card"><b>{{t('product.meetings.emptyTitle')}}</b><span>{{t('product.meetings.empty')}}</span><button @click="router.push({name:'home'})">{{t('product.meetings.new')}}</button></div></div>
</section></template>
<style scoped>.searchbox{display:flex;max-width:760px;margin-bottom:10px;position:relative}.searchbox input{flex:1;background:var(--ink-2);border:1px solid var(--border);padding:13px 44px 13px 15px;border-radius:8px 0 0 8px}.searchbox input:focus{border-color:var(--amber)}.searchbox .search{background:var(--amber);color:#160d09;padding:0 20px;border-radius:0 8px 8px 0;font-weight:700}.searchbox .clear{position:absolute;right:92px;top:7px;width:32px;height:32px;color:var(--text-3)}.search-summary{margin:12px 0;color:var(--text-3);font:10px var(--mono)}.results{display:grid;gap:7px;margin:0 0 24px;padding:12px;background:var(--ink-2);border:1px solid var(--border-soft);border-radius:10px}.results button{display:grid;grid-template-columns:180px 1fr auto;gap:16px;text-align:left;padding:10px;border-radius:6px}.results button:hover{background:var(--ink-3)}.results span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--text-2)}.results i{color:var(--amber);font-style:normal}.meeting-list{display:grid;gap:8px;margin-top:16px}.filter-bar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px;margin-top:14px}.filter-chips{display:flex;flex-wrap:wrap;gap:6px}.filter-chips button{padding:6px 12px;border:1px solid var(--border);border-radius:999px;font:10px var(--mono);color:var(--text-2)}.filter-chips button.active{border-color:var(--amber);background:var(--amber-soft);color:var(--amber)}.batch-bar{display:flex;align-items:center;gap:10px;font:10px var(--mono);color:var(--text-2)}.batch-bar .danger{padding:5px 10px;border:1px solid var(--red);border-radius:5px;color:var(--red)}.meeting-list article{display:grid;grid-template-columns:20px 80px 1fr auto auto;align-items:center;gap:16px;padding:18px 20px;background:var(--ink-2);border:1px solid var(--border-soft);border-radius:9px;cursor:pointer}.meeting-list article.selected{border-color:rgba(255,107,53,.45);background:var(--amber-soft)}.sel-box{accent-color:var(--amber);cursor:pointer}.meeting-list article:hover,.meeting-list article:focus{border-color:var(--border);background:var(--ink-3);outline:none}.status{font:9px var(--mono);color:var(--text-3);text-transform:uppercase}.status.ready{color:var(--green)}.status.processing{color:var(--teal)}.status.failed{color:var(--red)}.meeting-copy h3{font-size:15px}.meeting-copy p{color:var(--text-3);font:10px var(--mono);margin-top:4px}.meeting-copy small{display:block;color:var(--red);margin-top:6px}.open{color:var(--amber);font-size:18px}.delete{opacity:0;color:var(--red);font:10px var(--mono)}article:hover .delete,article:focus .delete,.delete:focus{opacity:1}.state-card{min-height:220px;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:8px;text-align:center;color:var(--text-3);border:1px dashed var(--border);border-radius:12px}.state-card b{color:var(--text);font:22px var(--serif)}.state-card button{color:var(--amber)}.state-card.error b{color:var(--red)}@media(max-width:700px){.results button{grid-template-columns:1fr}.results span{white-space:normal}.meeting-list article{grid-template-columns:62px 1fr auto}.open{display:none}.delete{opacity:1}}</style>
