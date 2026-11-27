# -*- coding: utf-8 -*-
"""On-demand localhost (127.0.0.1) Web configuration & diagnostics console."""
from __future__ import annotations

from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import secrets
import threading
from urllib.parse import urlparse

from wxmemsync.core.archive_db import ArchiveDB
from wxmemsync.core.config import (
    BootstrapConfig,
    SharedRules,
    VaultMeta,
    ensure_stignore,
)
from wxmemsync.wx4 import paths as wx4_paths

from .autostart import is_autostart_enabled, set_autostart
from .cold_backup import create_cold_backup
from .key_helper import (
    get_key_diagnostics,
    import_manual_img_key,
    import_manual_keys_json,
    import_manual_passphrase,
    launch_elevated_key_refresh,
)
from .secrets import LocalSecrets, validate_loopback_url
from .syncthing import SyncthingMonitor

HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>WxMemSync 控制台</title>
<style>
  :root{--bg:#f4f6f9;--card:#fff;--border:#e2e8f0;--text:#1e293b;--muted:#64748b;--pri:#2563eb;--ok:#16a34a;--warn:#d97706;--err:#dc2626;}
  body{font-family:"Microsoft YaHei",system-ui,sans-serif;background:var(--bg);color:var(--text);margin:0;padding:20px;}
  .wrap{max-width:1120px;margin:0 auto;}
  header{display:flex;justify-content:space-between;align-items:center;margin-bottom:16px;gap:12px;flex-wrap:wrap;}
  h1{font-size:20px;margin:0;}
  .badge{padding:4px 10px;border-radius:999px;font-size:12px;font-weight:600;color:#fff;white-space:nowrap;}
  .b-green{background:var(--ok);}.b-blue{background:var(--pri);}.b-yellow{background:var(--warn);}.b-red{background:var(--err);}
  .tabs{display:flex;gap:8px;margin-bottom:16px;flex-wrap:wrap;}
  .tab{padding:8px 16px;border:1px solid var(--border);background:var(--card);color:var(--text);border-radius:8px;cursor:pointer;font-size:14px;white-space:nowrap;}
  .tab:hover{background:#eef2ff;border-color:#bfdbfe;}
  .tab.active{background:var(--pri);color:#fff;border-color:var(--pri);}
  .panel{display:none;background:var(--card);border:1px solid var(--border);border-radius:10px;padding:20px;}
  .panel.active{display:block;}
  .row{display:grid;grid-template-columns:210px 1fr;gap:12px;align-items:center;margin-bottom:12px;}
  input[type=text],input[type=number],input[type=password],textarea,select{width:100%;box-sizing:border-box;padding:8px 10px;border:1px solid #cbd5e1;border-radius:6px;font-size:13px;}
  input[type=checkbox]{justify-self:start;width:18px;height:18px;cursor:pointer;margin:0;}
  button{padding:8px 14px;border:none;border-radius:6px;background:var(--pri);color:#fff;cursor:pointer;font-size:13px;white-space:nowrap;flex-shrink:0;}
  button.sec{background:#475569;} button.warn{background:var(--warn);} button.err{background:var(--err);}
  button.sm{padding:5px 10px;font-size:12px;}
  table{width:100%;border-collapse:collapse;font-size:13px;margin-top:10px;}
  th,td{border-bottom:1px solid var(--border);padding:8px 6px;text-align:left;vertical-align:middle;}
  pre{background:#0f172a;color:#e2e8f0;padding:12px;border-radius:8px;font-size:12px;overflow:auto;max-height:280px;}
  .msg{padding:10px 12px;border-radius:6px;margin-bottom:12px;background:#dbeafe;color:#1e40af;display:none;}
  .banner-warn{padding:10px 12px;border-radius:8px;margin-bottom:12px;background:#fef3c7;color:#92400e;border:1px solid #fcd34d;display:none;font-size:13px;}
  .chip{display:inline-flex;align-items:center;gap:6px;background:#f1f5f9;border:1px solid #cbd5e1;border-radius:999px;padding:4px 10px;font-size:12px;margin:4px 6px 4px 0;}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>WxMemSync 本地控制台</h1>
      <div id="subhead" style="font-size:12px;color:var(--muted);">加载中…</div>
    </div>
    <div style="display:flex;gap:8px;align-items:center;">
      <span id="statusBadge" class="badge b-blue">加载中</span>
      <button class="sec" onclick="loadState()">刷新状态</button>
      <button onclick="triggerSync()">立即同步</button>
    </div>
  </header>
  <div id="cloneBanner" class="banner-warn">检测到程序已迁移至新电脑（已自动分配新设备号），请核对下方目录配置并点击「保存配置并校验」。</div>
  <div id="toast" class="msg"></div>
  <div class="tabs">
    <button class="tab active" onclick="showTab(0,this)">1. 路径与 Syncthing</button>
    <button class="tab" onclick="showTab(1,this)">2. 会话分层与规则</button>
    <button class="tab" onclick="showTab(2,this)">3. 密钥应急管理</button>
    <button class="tab" onclick="showTab(3,this)">4. 诊断、清理与冷备份</button>
  </div>

  <div class="panel active" id="p0">
    <div class="row"><label>本机私有目录</label><input type="text" id="cfg_priv"></div>
    <div class="row"><label>同步区根目录 (sync_root)</label><input type="text" id="cfg_sync"></div>
    <div class="row"><label>MD 输出目录 (md_output_root)</label><input type="text" id="cfg_md"></div>
    <div class="row"><label>同步间隔 (分钟)</label><input type="number" id="cfg_int" min="1" max="1440"></div>
    <div class="row"><label>MD 文件只读保护 (READONLY)</label><input type="checkbox" id="cfg_ro"></div>
    <div class="row"><label>开机自动静默启动</label><input type="checkbox" id="cfg_auto"></div>
    <div class="row"><label>Syncthing 本机 API 地址</label><input type="text" id="cfg_sturl" placeholder="http://127.0.0.1:8384"></div>
    <div class="row"><label>Syncthing API Key</label><input type="password" id="cfg_stkey" placeholder="未配置（仅存于本机 local_secrets.json）"></div>
    <div style="display:flex;gap:10px;margin-top:12px;">
      <button onclick="saveConfig()">保存配置并校验</button>
      <button class="sec" onclick="fixStignore()">一键校验/修复 .stignore</button>
    </div>
  </div>

  <div class="panel" id="p1">
    <div style="display:flex;gap:8px;margin-bottom:10px;align-items:center;flex-wrap:wrap;">
      <input type="text" id="sess_q" style="flex:1;min-width:220px;" placeholder="搜索会话名称或 wxid..." oninput="resetAndRenderSessions()">
      <select id="sess_filter" style="width:170px;" onchange="resetAndRenderSessions()">
        <option value="all">全部会话</option>
        <option value="groups">仅群聊</option>
        <option value="dms">仅私聊</option>
        <option value="primary">主记忆区 (primary)</option>
        <option value="archive">普通归档 (archive)</option>
        <option value="hidden">已隐藏 (hidden)</option>
      </select>
      <span id="sess_count" style="font-size:12px;color:var(--muted);"></span>
    </div>
    <table>
      <thead><tr><th>显示名</th><th>wxid</th><th>稳定目录</th><th>消息数</th><th>当前分层</th><th>操作</th></tr></thead>
      <tbody id="sess_body"></tbody>
    </table>
    <div id="sess_more_wrap" style="margin-top:10px;display:none;">
      <button class="sec" onclick="loadMoreSessions()">加载更多会话</button>
    </div>
    <hr style="margin:20px 0;border:none;border-top:1px solid var(--border);">
    <h3 style="margin-top:0;">彻底忽略名单（仅向前生效，不回溯擦除历史）</h3>
    <div style="display:flex;gap:8px;margin-bottom:10px;max-width:560px;">
      <input type="text" id="ignore_input" placeholder="输入需忽略的 wxid 或群号（filehelper 与本人受保护）">
      <button class="warn" onclick="addIgnore()">加入忽略</button>
    </div>
    <div id="ignore_list_box"></div>
  </div>

  <div class="panel" id="p2">
    <div id="key_diag" style="margin-bottom:14px;font-size:13px;"></div>
    <div style="margin-bottom:16px;">
      <button class="warn" onclick="uacRefresh()">一键 UAC 提权刷新微信密钥</button>
    </div>
    <h3>应急手动导入（微信升级临时兜底）</h3>
    <div class="row"><label>64位 Passphrase</label><div style="display:flex;gap:8px;"><input type="text" id="imp_pass"><button onclick="importKey('passphrase')">导入派生</button></div></div>
    <div class="row"><label>V2 图片 AES 密钥</label><div style="display:flex;gap:8px;"><input type="text" id="imp_img"><button onclick="importKey('img_key')">保存图片密钥</button></div></div>
    <div class="row"><label>完整 wx4_keys.json</label><div><textarea id="imp_json" rows="4"></textarea><button style="margin-top:6px;" onclick="importKey('keys_json')">导入 JSON</button></div></div>
  </div>

  <div class="panel" id="p3">
    <div id="diag_box" style="font-size:13px;margin-bottom:14px;"></div>
    <h3>孤儿媒体扫描与手动清理</h3>
    <div style="display:flex;gap:8px;margin-bottom:10px;">
      <button class="sec" onclick="scanOrphans()">扫描无引用孤儿媒体</button>
      <button class="err" onclick="cleanOrphans()">确认清理孤儿媒体</button>
    </div>
    <div id="orphan_res" style="font-size:13px;margin-bottom:16px;color:var(--muted);">尚未扫描</div>
    <h3>一键冷备份到移动硬盘</h3>
    <div class="row"><label>移动硬盘目标目录</label><div style="display:flex;gap:8px;"><input type="text" id="bak_dir" placeholder="例如 E:\\WxBackup"><button onclick="runBackup()">开始冷备份</button></div></div>
    <div class="row"><label>附带便携程序源码</label><input type="checkbox" id="bak_port" checked></div>
    <h3>脱敏运行日志</h3>
    <pre id="log_box"></pre>
  </div>
</div>
<script>
const TOKEN = __CSRF_TOKEN__;
let STATE = null;
let SESS_LIMIT = 100;

function escHtml(s){
  return String(s ?? '').replace(/[&<>"']/g, c => ({
    '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'
  }[c]));
}
function toast(msg, isErr=false){
  const el=document.getElementById('toast');
  el.textContent=msg;
  el.style.display='block';
  el.style.background=isErr?'#fee2e2':'#dbeafe';
  el.style.color=isErr?'#991b1b':'#1e40af';
}
function showTab(idx, btn){
  document.querySelectorAll('.tab').forEach(t=>t.classList.remove('active'));
  document.querySelectorAll('.panel').forEach(p=>p.classList.remove('active'));
  btn.classList.add('active');
  document.getElementById('p'+idx).classList.add('active');
}
async function api(path, method='GET', body=null){
  const opts={method, headers:{'X-CSRF-Token': TOKEN}};
  if(body!==null){opts.headers['Content-Type']='application/json'; opts.body=JSON.stringify(body);}
  const r=await fetch(path, opts);
  const d=await r.json();
  if(!r.ok) throw new Error(d.error || ('HTTP '+r.status));
  return d;
}
async function loadState(){
  try{
    STATE = await api('/api/state');
    const b = STATE.bootstrap;
    document.getElementById('subhead').textContent = `设备: ${b.device_id} | 绑定账号: ${STATE.owner_wxid || '未初始化'} | 待补解图片: ${STATE.pending_media_count}`;
    document.getElementById('cloneBanner').style.display = b.cloned_detected ? 'block' : 'none';
    const sb = document.getElementById('statusBadge');
    sb.className = 'badge b-'+(STATE.status.color || 'green');
    sb.textContent = STATE.status.summary || '就绪';
    document.getElementById('cfg_priv').value = b.local_private_dir;
    document.getElementById('cfg_sync').value = b.sync_root;
    document.getElementById('cfg_md').value = b.md_output_root;
    document.getElementById('cfg_int').value = b.sync_interval_minutes;
    document.getElementById('cfg_ro').checked = !!b.readonly_md;
    document.getElementById('cfg_auto').checked = !!STATE.autostart;
    document.getElementById('cfg_sturl').value = b.syncthing_url || 'http://127.0.0.1:8384';
    document.getElementById('cfg_stkey').value = '';
    document.getElementById('cfg_stkey').placeholder = STATE.has_syncthing_api_key
      ? '已配置（留空保持不变）'
      : '未配置（仅存于本机 local_secrets.json）';

    const kd = STATE.key_diagnostics || {};
    document.getElementById('key_diag').innerHTML =
      `微信进程: <b>${kd.weixin_online?'在线':'离线'}</b> | 数据库密钥覆盖: <b>${kd.covered||0}/${kd.essential_total||0}</b> | 图片密钥: <b>${kd.has_img_key?'有':'无'}</b> | kvcomm: <b>${kd.kvcomm_ready?'就绪':'缺缓存'}</b>`;

    const st = STATE.syncthing || {};
    const stDesc = st.online
      ? `在线 (${st.completion_pct!==undefined?Number(st.completion_pct).toFixed(1)+'%':'100%'}, 对端 ${st.connected_peers||0}/${st.total_peers||0})`
      : escHtml(st.error || '未配置 API Key');
    document.getElementById('diag_box').innerHTML =
      `Syncthing: <b>${stDesc}</b> | 冲突文件: <b>${(st.conflicts||[]).length}</b> | 设备分段统计: <code>${escHtml(JSON.stringify(STATE.devices))}</code>`;
    document.getElementById('log_box').textContent = (STATE.recent_logs || []).join('\\n');
    renderSessions();
    renderIgnoreList();
  }catch(e){ toast('加载失败: '+e.message, true); }
}
function resetAndRenderSessions(){ SESS_LIMIT = 100; renderSessions(); }
function loadMoreSessions(){ SESS_LIMIT += 100; renderSessions(); }
function renderSessions(){
  if(!STATE) return;
  const q=(document.getElementById('sess_q').value||'').toLowerCase();
  const flt=document.getElementById('sess_filter').value||'all';
  const filtered=(STATE.sessions||[]).filter(s=>{
    if(flt==='groups' && !s.is_group) return false;
    if(flt==='dms' && s.is_group) return false;
    if((flt==='primary'||flt==='archive'||flt==='hidden') && s.tier!==flt) return false;
    if(q && !(s.display_name||'').toLowerCase().includes(q) && !s.session_wxid.toLowerCase().includes(q)) return false;
    return true;
  });
  const shown = filtered.slice(0, SESS_LIMIT);
  document.getElementById('sess_count').textContent = `显示 ${shown.length} / ${filtered.length} 个会话`;
  document.getElementById('sess_more_wrap').style.display = filtered.length > SESS_LIMIT ? 'block' : 'none';

  const tbody=document.getElementById('sess_body');
  tbody.innerHTML='';
  for(const s of shown){
    const tr=document.createElement('tr');
    const wx = escHtml(s.session_wxid);
    const dn = escHtml(s.display_name);
    const sd = escHtml(s.stable_dir);
    const btns = s.is_group
      ? `<button class="sm" data-act="tier" data-tier="primary" data-wxid="${wx}">星标重要</button> `
        + `<button class="sm sec" data-act="tier" data-tier="archive" data-wxid="${wx}">普通归档</button> `
        + `<button class="sm warn" data-act="tier" data-tier="hidden" data-wxid="${wx}">隐藏</button>`
      : `<button class="sm sec" data-act="rename" data-wxid="${wx}" data-dir="${sd}">改目录名</button>`;
    tr.innerHTML=`<td>${dn}</td><td><code>${wx}</code></td><td>${sd}</td><td>${s.msg_count}</td><td><b>${escHtml(s.tier)}</b></td><td>${btns}</td>`;
    tbody.appendChild(tr);
  }
}
function renderIgnoreList(){
  const box=document.getElementById('ignore_list_box');
  const list=(STATE && STATE.rules && STATE.rules.ignore_list) || [];
  if(!list.length){ box.innerHTML='<span style="font-size:12px;color:var(--muted);">当前忽略名单为空</span>'; return; }
  box.innerHTML = list.map(w=>`<span class="chip"><code>${escHtml(w)}</code><button class="sm err" data-act="unignore" data-wxid="${escHtml(w)}">移除</button></span>`).join('');
}
document.getElementById('sess_body').addEventListener('click', async (ev)=>{
  const btn = ev.target.closest('button[data-act]');
  if(!btn) return;
  const act = btn.dataset.act;
  const wxid = btn.dataset.wxid;
  if(act==='tier') await setTier(wxid, btn.dataset.tier);
  if(act==='rename') await renameDir(wxid, btn.dataset.dir||'');
});
document.getElementById('ignore_list_box').addEventListener('click', async (ev)=>{
  const btn = ev.target.closest('button[data-act="unignore"]');
  if(!btn) return;
  try{ await api('/api/rules/session','POST',{session_wxid:btn.dataset.wxid, action:'unignore'}); toast('已移出忽略名单'); loadState(); }catch(e){toast(e.message,true);}
});
async function addIgnore(){
  const v=(document.getElementById('ignore_input').value||'').trim();
  if(!v) return;
  try{ await api('/api/rules/session','POST',{session_wxid:v, action:'ignore'}); document.getElementById('ignore_input').value=''; toast('已加入忽略名单（仅向前生效）'); loadState(); }catch(e){toast(e.message,true);}
}
async function triggerSync(){ try{ await api('/api/sync','POST',{}); toast('已触发后台同步'); setTimeout(loadState,1200);}catch(e){toast(e.message,true);} }
async function saveConfig(){
  try{
    await api('/api/config','POST',{
      local_private_dir:document.getElementById('cfg_priv').value,
      sync_root:document.getElementById('cfg_sync').value,
      md_output_root:document.getElementById('cfg_md').value,
      sync_interval_minutes:Number(document.getElementById('cfg_int').value),
      readonly_md:document.getElementById('cfg_ro').checked,
      autostart:document.getElementById('cfg_auto').checked,
      syncthing_url:document.getElementById('cfg_sturl').value,
      syncthing_api_key:document.getElementById('cfg_stkey').value
    });
    toast('配置已保存并完成校验'); loadState();
  }catch(e){toast(e.message,true);}
}
async function fixStignore(){ try{ const r=await api('/api/stignore/fix','POST',{}); toast('已校验 .stignore，新增规则数: '+r.added.length); }catch(e){toast(e.message,true);} }
async function setTier(wxid, tier){ try{ await api('/api/rules/session','POST',{session_wxid:wxid,tier}); toast('已更新分层并触发重排'); loadState(); }catch(e){toast(e.message,true);} }
async function renameDir(wxid, cur){
  const v=prompt('输入新的稳定目录名:', cur);
  if(!v) return;
  try{ await api('/api/rules/session','POST',{session_wxid:wxid,dir_override:v}); toast('目录覆盖已保存'); loadState(); }catch(e){toast(e.message,true);}
}
async function uacRefresh(){ try{ const r=await api('/api/keys/uac','POST',{}); toast(r.launched?'已弹出 UAC 提权窗口，请确认后等待完成':'无法拉起提权窗口', !r.launched); }catch(e){toast(e.message,true);} }
async function importKey(mode){
  const val = mode==='passphrase'?document.getElementById('imp_pass').value:(mode==='img_key'?document.getElementById('imp_img').value:document.getElementById('imp_json').value);
  try{ const r=await api('/api/keys/import','POST',{mode,value:val}); toast('导入成功: '+JSON.stringify(r)); loadState(); }catch(e){toast(e.message,true);}
}
async function scanOrphans(){ try{ const r=await api('/api/orphans/scan','POST',{}); document.getElementById('orphan_res').textContent=`可清理孤儿媒体: ${r.count} 个文件，共 ${r.total_mb} MB`; }catch(e){toast(e.message,true);} }
async function cleanOrphans(){
  if(!confirm('确认删除所有无主记忆区引用的孤儿媒体文件吗？')) return;
  try{ const r=await api('/api/orphans/clean','POST',{}); document.getElementById('orphan_res').textContent=`已清理 ${r.deleted_files} 个文件，释放 ${(r.freed_bytes/1024/1024).toFixed(2)} MB`; }catch(e){toast(e.message,true);}
}
async function runBackup(){
  try{ const r=await api('/api/backup','POST',{target_dir:document.getElementById('bak_dir').value, include_portable:document.getElementById('bak_port').checked}); toast('冷备份完成: '+r.backup_dir+' ('+r.files_copied+' 文件)'); }catch(e){toast(e.message,true);}
}
loadState();
</script>
</body>
</html>
"""


class LocalWebConsole:
    """Thread-safe localhost HTTP console bound strictly to 127.0.0.1."""

    def __init__(self, bootstrap_path: str, scheduler=None, portable_dir: str | None = None):
        self.bootstrap_path = bootstrap_path
        self.scheduler = scheduler
        self.portable_dir = portable_dir
        self.csrf_token = secrets.token_urlsafe(24)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/?token={self.csrf_token}"

    def _gather_state(self) -> dict:
        cfg = BootstrapConfig.load_or_init(self.bootstrap_path)
        events_root = cfg.events_root()
        meta = VaultMeta.load(events_root)
        rules = SharedRules.load_or_init(events_root) if os.path.isdir(events_root) else SharedRules()
        acc = None
        try:
            acc = wx4_paths.find_account()
        except Exception:
            acc = None
        owner_wxid = meta.owner_wxid if meta else (acc or {}).get("wxid", "")
        priv_dir = cfg.private_account_dir(owner_wxid) if owner_wxid else cfg.local_private_dir

        sessions = []
        archive_p = os.path.join(priv_dir, "archive.db")
        if owner_wxid and os.path.isfile(archive_p):
            with ArchiveDB(archive_p) as db:
                sessions = db.list_sessions(tier="all", limit=5000)

        db_storage = (acc or {}).get("db_storage", "")
        key_diag = get_key_diagnostics(
            db_storage,
            os.path.join(priv_dir, "wx4_keys.json"),
            os.path.join(priv_dir, "wx4_img_key.txt"),
        )

        devices_summary = {}
        dev_root = os.path.join(events_root, "devices")
        if os.path.isdir(dev_root):
            for dev in sorted(os.listdir(dev_root)):
                dp = os.path.join(dev_root, dev)
                if not os.path.isdir(dp):
                    continue
                cnt = 0
                latest_mtime = 0
                for r, _d, fs in os.walk(dp):
                    for fn in fs:
                        if fn.endswith(".jsonl"):
                            cnt += 1
                            try:
                                latest_mtime = max(latest_mtime, int(os.path.getmtime(os.path.join(r, fn))))
                            except OSError:
                                pass
                devices_summary[dev] = {
                    "segments": cnt,
                    "last_time": datetime.fromtimestamp(latest_mtime).strftime("%Y-%m-%d %H:%M") if latest_mtime else "-",
                }

        pending_cnt = 0
        pending_p = os.path.join(priv_dir, "media_pending.jsonl")
        if os.path.isfile(pending_p):
            try:
                pending_cnt = sum(1 for ln in open(pending_p, encoding="utf-8") if ln.strip())
            except OSError:
                pass

        recent_logs = []
        log_p = os.path.join(priv_dir, "logs", "wxmemsync.log")
        if os.path.isfile(log_p):
            try:
                with open(log_p, "r", encoding="utf-8", errors="replace") as f:
                    recent_logs = [ln.rstrip("\r\n") for ln in f.readlines()[-60:]]
            except OSError:
                pass

        has_st_key = bool(owner_wxid and LocalSecrets.load(priv_dir).syncthing_api_key)
        snap_dict = {"color": "green", "summary": "就绪"}
        st_dict = {}
        if self.scheduler is not None:
            snap = self.scheduler.snapshot()
            snap_dict = {"color": snap.color, "summary": snap.summary, "syncing": snap.syncing}
            st_dict = snap.syncthing or {}
        elif owner_wxid:
            api_key = LocalSecrets.load(priv_dir).syncthing_api_key
            try:
                st = SyncthingMonitor(cfg.syncthing_url, api_key, cfg.sync_root).check()
                st_dict = {
                    "configured": st.configured,
                    "online": st.online,
                    "completion_pct": st.completion_pct,
                    "connected_peers": st.connected_peers,
                    "total_peers": st.total_peers,
                    "conflicts": st.conflicts,
                    "error": st.error,
                }
            except Exception:
                pass

        return {
            "owner_wxid": owner_wxid,
            "bootstrap": {
                "device_id": cfg.device_id,
                "local_private_dir": cfg.local_private_dir,
                "sync_root": cfg.sync_root,
                "md_output_root": cfg.md_output_root,
                "sync_interval_minutes": cfg.sync_interval_minutes,
                "readonly_md": cfg.readonly_md,
                "syncthing_url": cfg.syncthing_url,
                "cloned_detected": cfg.cloned_detected,
            },
            "has_syncthing_api_key": has_st_key,
            "autostart": is_autostart_enabled(),
            "status": snap_dict,
            "syncthing": st_dict,
            "key_diagnostics": key_diag,
            "devices": devices_summary,
            "pending_media_count": pending_cnt,
            "rules": {
                "starred_groups": rules.starred_groups,
                "hidden_groups": rules.hidden_groups,
                "ignore_list": rules.ignore_list,
            },
            "sessions": sessions,
            "recent_logs": recent_logs,
        }

    def _build_handler(self):
        console = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _send_json(self, code: int, payload: dict) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self) -> dict:
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    return {}
                raw = self.rfile.read(length)
                return json.loads(raw.decode("utf-8"))

            def _require_csrf(self) -> bool:
                tok = self.headers.get("X-CSRF-Token") or ""
                if tok != console.csrf_token:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Invalid CSRF token"})
                    return False
                return True

            def do_GET(self):
                parsed = urlparse(self.path)
                if parsed.path == "/":
                    html_doc = HTML_TEMPLATE.replace(
                        "__CSRF_TOKEN__", json.dumps(console.csrf_token)
                    ).encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html_doc)))
                    self.end_headers()
                    self.wfile.write(html_doc)
                    return
                if parsed.path == "/api/state":
                    try:
                        self._send_json(HTTPStatus.OK, console._gather_state())
                    except Exception as exc:
                        self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

            def do_POST(self):
                if not self._require_csrf():
                    return
                parsed = urlparse(self.path)
                try:
                    body = self._read_json()
                    if parsed.path == "/api/sync":
                        if console.scheduler:
                            console.scheduler.trigger_now()
                        self._send_json(HTTPStatus.OK, {"ok": True})
                        return

                    cfg = BootstrapConfig.load_or_init(console.bootstrap_path)
                    events_root = cfg.events_root()
                    meta = VaultMeta.load(events_root)
                    acc = wx4_paths.find_account()
                    owner_wxid = meta.owner_wxid if meta else (acc or {}).get("wxid", "")
                    priv_dir = cfg.private_account_dir(owner_wxid) if owner_wxid else cfg.local_private_dir

                    if parsed.path == "/api/config":
                        new_url = validate_loopback_url(body.get("syncthing_url") or "http://127.0.0.1:8384")
                        cfg.local_private_dir = body.get("local_private_dir") or cfg.local_private_dir
                        cfg.sync_root = body.get("sync_root") or cfg.sync_root
                        cfg.md_output_root = body.get("md_output_root") or cfg.md_output_root
                        cfg.sync_interval_minutes = max(1, int(body.get("sync_interval_minutes") or 15))
                        cfg.readonly_md = bool(body.get("readonly_md", True))
                        cfg.syncthing_url = new_url
                        cfg.validate_paths()
                        cfg.save(console.bootstrap_path)

                        st_key = (body.get("syncthing_api_key") or "").strip()
                        if st_key and owner_wxid:
                            sec = LocalSecrets.load(priv_dir)
                            sec.syncthing_api_key = st_key
                            sec.save()
                        if "autostart" in body:
                            set_autostart(
                                bool(body["autostart"]),
                                console.bootstrap_path,
                                portable_dir=console.portable_dir,
                            )
                        if os.path.isdir(cfg.sync_root):
                            ensure_stignore(cfg.sync_root, cfg.md_output_root)
                        if console.scheduler:
                            console.scheduler.trigger_now()
                        self._send_json(HTTPStatus.OK, {"ok": True})
                        return

                    if parsed.path == "/api/stignore/fix":
                        added = ensure_stignore(cfg.sync_root, cfg.md_output_root)
                        self._send_json(HTTPStatus.OK, {"ok": True, "added": added})
                        return

                    if parsed.path == "/api/rules/session":
                        swxid = (body.get("session_wxid") or "").strip()
                        if not swxid:
                            raise ValueError("缺少 session_wxid")
                        rules = SharedRules.load_or_init(events_root)
                        action = body.get("action")
                        if action == "ignore":
                            if rules.is_protected_session(swxid, owner_wxid):
                                raise ValueError("受保护会话（文件传输助手/本人）禁止加入忽略名单")
                            if swxid not in rules.ignore_list:
                                rules.ignore_list.append(swxid)
                        elif action == "unignore":
                            rules.ignore_list = [x for x in rules.ignore_list if x != swxid]

                        if "tier" in body:
                            t = body["tier"]
                            rules.starred_groups = [x for x in rules.starred_groups if x != swxid]
                            rules.hidden_groups = [x for x in rules.hidden_groups if x != swxid]
                            if t == "primary":
                                rules.starred_groups.append(swxid)
                            elif t == "hidden":
                                rules.hidden_groups.append(swxid)
                        if "dir_override" in body:
                            val = (body["dir_override"] or "").strip()
                            if val:
                                rules.dir_overrides[swxid] = val
                            else:
                                rules.dir_overrides.pop(swxid, None)
                        rules.save(events_root)

                        archive_p = os.path.join(priv_dir, "archive.db")
                        if owner_wxid and os.path.isfile(archive_p):
                            with ArchiveDB(archive_p) as db:
                                db.reconcile_rules(rules, owner_wxid)
                        if console.scheduler:
                            console.scheduler.trigger_now()
                        self._send_json(HTTPStatus.OK, {"ok": True})
                        return

                    if parsed.path == "/api/keys/uac":
                        launched = launch_elevated_key_refresh(console.bootstrap_path, owner_wxid)
                        self._send_json(HTTPStatus.OK, {"launched": launched})
                        return

                    if parsed.path == "/api/keys/import":
                        mode = body.get("mode")
                        val = body.get("value") or ""
                        db_storage = (acc or {}).get("db_storage", "")
                        key_file = os.path.join(priv_dir, "wx4_keys.json")
                        img_key_file = os.path.join(priv_dir, "wx4_img_key.txt")
                        if mode == "passphrase":
                            cnt = import_manual_passphrase(val, db_storage, key_file)
                            self._send_json(HTTPStatus.OK, {"imported": cnt})
                        elif mode == "keys_json":
                            cnt = import_manual_keys_json(val, db_storage, key_file)
                            self._send_json(HTTPStatus.OK, {"imported": cnt})
                        elif mode == "img_key":
                            import_manual_img_key(val, img_key_file)
                            self._send_json(HTTPStatus.OK, {"imported": 1})
                        else:
                            raise ValueError(f"未知导入模式: {mode}")
                        return

                    if parsed.path == "/api/orphans/scan":
                        archive_p = os.path.join(priv_dir, "archive.db")
                        with ArchiveDB(archive_p) as db:
                            orphans = db.scan_orphan_media(cfg.media_root())
                        total_mb = round(sum(o["bytes"] for o in orphans) / (1024 * 1024), 2)
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "count": len(orphans),
                                "total_mb": total_mb,
                                "samples": [o["rel_path"] for o in orphans[:20]],
                            },
                        )
                        return

                    if parsed.path == "/api/orphans/clean":
                        archive_p = os.path.join(priv_dir, "archive.db")
                        with ArchiveDB(archive_p) as db:
                            res = db.clean_orphan_media(cfg.media_root())
                        self._send_json(HTTPStatus.OK, res)
                        return

                    if parsed.path == "/api/backup":
                        target_dir = (body.get("target_dir") or "").strip()
                        inc_port = bool(body.get("include_portable", True))
                        res = create_cold_backup(
                            cfg.sync_root,
                            target_dir,
                            portable_dir=console.portable_dir if inc_port else None,
                        )
                        self._send_json(HTTPStatus.OK, res)
                        return

                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        return Handler

    def start(self) -> str:
        if self._server is None:
            self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._build_handler())
            self.port = int(self._server.server_address[1])
            self._thread = threading.Thread(
                target=self._server.serve_forever, name="WxMemSyncWebUI", daemon=True
            )
            self._thread.start()
        return self.url

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
            if self._thread and self._thread.is_alive():
                self._thread.join(timeout=2.0)
            self._thread = None
