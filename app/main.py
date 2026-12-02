import json
import re
import threading
from pathlib import Path
from typing import Any
from datetime import datetime, timedelta, timezone

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import Base, engine, get_db
from .config import get_settings
from .models import Group, GroupIngestionState, GroupMember, MessageContext, RouteDecisionLog, JiraStaffAccount, Requirement, RequirementAttachmentLink, RequirementJiraLink, RequirementObsidianLink, RequirementStatusUpdate, WechatAttachment, WechatMessage
from .schemas import AttachmentLinkDecision, AttachmentRead, BackfillRequest, DesktopBridgeHeartbeat, DesktopBridgeJobComplete, DesktopBridgeJobFail, GroupCreate, GroupEnable, GroupRead, JiraStaffAccountRead, JiraStaffAccountUpsert, MemberCreate, MemberRead, MessageIn, MessageRead, RequirementRead
from .desktop_bridge_service import authorize_bridge, bridge_status, complete_job, enqueue_attachment, fail_job, heartbeat, lease_next_job
from .jira_client import JiraBridgeClient, JiraBridgeError, delete_issue_via_bridge, jira_link_for_requirement, jira_sync_needed, sync_requirement_to_jira, wechat_internal_contacts
from .mcp_server import _ranked_matches
from .requirement_files import store_requirement_file
from .services import _log_route_decision, backfill_missed_messages, confirm_pending_requirement, deduplicate_requirements, ingest_message, rebuild_all_requirement_attachment_candidates, rebuild_requirements, repair_requirement_dates, review_all_requirement_attachment_candidates
from .ticket_statuses import status_payload
from .ticket_status_service import infer_requirement_statuses_from_discussion, process_pending_ticket_status_updates
from .wechat_connector import wechat_connector
from .logging_config import configure_logging
from .requirement_categories import category_label
from .ocr import get_engine as _get_ocr_engine, ocr_image as _ocr_image
from .obsidian_service import (
    ObsidianTicketError,
    obsidian_link_for_requirement,
    obsidian_worker,
    process_ready_obsidian_notes,
    stage_requirement_for_obsidian,
    stage_unstaged_requirements,
    sync_via_obsidian,
)

Base.metadata.create_all(bind=engine)
configure_logging()
app = FastAPI(title="WeChat Requirement Collector", version="0.1.0")

# ===== 内部试用访问门禁（访问码留空则整体停用）=====
from fastapi.responses import JSONResponse, RedirectResponse
import re as _re_gate

def _access_codes() -> dict[str, str]:
    s = get_settings()
    codes = {}
    if s.access_operator_code:
        codes[s.access_operator_code] = "operator"
    if s.access_trial_code:
        codes[s.access_trial_code] = "trial"
    return codes

@app.middleware("http")
async def access_gate(request, call_next):
    codes = _access_codes()
    if not codes:
        request.state.role = "operator"
        return await call_next(request)
    path = request.url.path
    if path == "/login" or path.startswith("/api/access/") or path == "/favicon.ico":
        return await call_next(request)
    role = codes.get(request.cookies.get("access_code", ""))
    if role is None:
        if path.startswith("/api/"):
            return JSONResponse({"detail": "未登录或访问码无效"}, status_code=401)
        return RedirectResponse("/login", status_code=302)
    # 2026-11 修正：trial 与 operator 同为全功能操作（合并确认/标记/附件匹配等）。
    # 两码仅用于区分人员组；危险操作由全局暂停开关与确认弹窗兜底。
    request.state.role = role
    return await call_next(request)

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    error = request.query_params.get("error")
    err_html = '<p style="color:#d92d20;margin:8px 0">访问码无效，请重试</p>' if error else ""
    page = """<!doctype html><html><head><meta charset="utf-8"><title>访问验证</title>
<style>body{font-family:system-ui;display:flex;justify-content:center;align-items:center;height:100vh;background:#f6f8fa}
.box{background:#fff;border:1px solid #ddd;border-radius:12px;padding:32px;width:320px;text-align:center}
input{width:100%;padding:10px;margin:12px 0;border:1px solid #ccc;border-radius:6px;box-sizing:border-box}
button{width:100%;padding:10px;background:#1677ff;color:#fff;border:0;border-radius:6px;cursor:pointer}</style></head>
<body><div class="box"><h2>微信需求采集器</h2>__ERROR_SLOT__
<form method="post" action="/api/access/login">
<input name="code" type="password" placeholder="访问码" required autofocus>
<button type="submit">进入系统</button></form></div></body></html>""".replace("__ERROR_SLOT__", err_html)
    return HTMLResponse(page)

@app.post("/api/access/login")
def access_login(request: Request, response: Response, code: str = Form("")):
    codes = _access_codes()
    role = codes.get(code)
    if role is None:
        # 登录页表单流程：失败回到登录页并带错误标记
        resp = RedirectResponse("/login?error=1", status_code=302)
        return resp
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie("access_code", code, max_age=60 * 60 * 24 * 30, httponly=True, samesite="lax")
    return resp

@app.get("/api/access/me")
def access_me(request: Request):
    codes = _access_codes()
    if not codes:
        return {"role": "operator", "auth_enabled": False}
    role = codes.get(request.cookies.get("access_code", ""))
    return {"role": role or "none", "auth_enabled": True}

# ===== 访问门禁结束 =====
SHANGHAI = timezone(timedelta(hours=8), name="CST")


def _display_time(value):
    """The local database stores naive UTC; the dashboard serves China time."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(SHANGHAI)


def _json_list(value: str | None) -> list[str]:
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return [value] if str(value).strip() else []
    if isinstance(parsed, list):
        return [str(item) for item in parsed if str(item).strip()]
    return [str(parsed)] if str(parsed).strip() else []


def _message_reference(message: WechatMessage) -> dict:
    # 2026-11 载荷瘦身：卡片审阅 500 字足够，超出以 … 标注；
    # 完整原文永远可在消息接口/微信里追溯
    content = message.content or ""
    if len(content) > 500:
        content = content[:500] + " …(截断)"
    return {
        "source_message_id": message.source_message_id,
        "sender_name": message.sender_name,
        "sender_role": message.sender_role,
        "content": content,
        "message_time": _display_time(message.message_time),
        "created_at": _display_time(message.created_at),
        "ingested_at": _display_time(message.created_at),
        "capture_delay_seconds": message.capture_delay_seconds,
    }


def _attachment_payload(item: WechatAttachment, include_text: bool = False) -> dict:
    payload = {
        "id": item.id,
        "attachment_type": item.attachment_type,
        "local_path": item.local_path,
        "thumbnail_path": item.thumbnail_path,
        "original_path": item.original_path,
        "width": item.width,
        "height": item.height,
        "is_original": item.is_original,
        "source_ref": item.source_ref,
        "file_name": item.file_name,
        "mime_type": item.mime_type,
        "sha256": item.sha256,
        "file_size": item.file_size,
        "source_md5": item.source_md5,
        "processing_status": item.processing_status,
        "download_url": f"/api/attachments/{item.id}" if item.local_path else None,
        "retrieve_url": f"/api/attachments/{item.id}/retrieve",
    }
    if include_text:
        payload["ocr_text"] = item.ocr_text
        payload["analysis_json"] = item.analysis_json
    return payload


def _requirement_attachment_links(
    db: Session, requirement: Requirement, state: str
) -> list[dict]:
    """Return only explicit evidence links, never every attachment in a context."""
    rows = db.execute(
        select(RequirementAttachmentLink, WechatAttachment, WechatMessage)
        .join(WechatAttachment, WechatAttachment.id == RequirementAttachmentLink.attachment_id)
        .join(WechatMessage, WechatMessage.id == WechatAttachment.message_id)
        .where(
            RequirementAttachmentLink.requirement_id == requirement.id,
            RequirementAttachmentLink.state == state,
        )
        .order_by(WechatMessage.message_time, RequirementAttachmentLink.id)
    ).all()
    return [
        {
            **_attachment_payload(attachment),
            "link_id": link.id,
            "link_state": link.state,
            "link_confidence": link.confidence,
            "link_reason": link.reason,
            "decision_source": link.decision_source,
            "source_message_id": message.source_message_id,
            "message_content": message.content,
            "sender_name": message.sender_name,
            "message_time": _display_time(message.message_time),
        }
        for link, attachment, message in rows
    ]


def _status_update_payload(db: Session, requirement_id: int) -> dict | None:
    row = db.scalar(
        select(RequirementStatusUpdate)
        .where(RequirementStatusUpdate.requirement_id == requirement_id)
        .order_by(RequirementStatusUpdate.message_time.desc(), RequirementStatusUpdate.id.desc())
    )
    if row is None:
        return None
    return {
        "id": row.id,
        "requirement_id": row.requirement_id,
        "source_message_id": row.source_message_id,
        "jira_key": row.jira_key,
        "status_key": row.status_key,
        "jira_status_name": row.jira_status_name,
        "status_label": row.status_label,
        "confidence": row.confidence,
        "evidence": row.evidence,
        "reason": row.reason,
        "state": row.state,
        "attempt_count": row.attempt_count,
        "last_error": row.last_error,
        "message_time": _display_time(row.message_time),
        "detected_at": _display_time(row.detected_at),
        "synced_at": _display_time(row.synced_at),
    }


@app.get("/", response_class=HTMLResponse)
def root() -> str:
    return """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>微信客户需求采集器</title>
<style>
body{font-family:system-ui,"Microsoft YaHei",sans-serif;max-width:1020px;margin:24px auto;padding:0 18px;background:#f6f8fa;color:#17202a}
h1{font-size:22px;margin:0}h2{font-size:16px;margin:0 0 4px}
.header{display:flex;align-items:baseline;gap:12px}
.muted{color:#667085;font-size:13px}
.fb-overlay{position:fixed;inset:0;background:rgba(15,23,42,.45);display:none;justify-content:center;align-items:center;z-index:99}
.fb-box{background:#fff;border-radius:12px;padding:20px 24px;width:420px;max-width:92vw;box-shadow:0 12px 32px rgba(0,0,0,.18)}
.fb-box h3{margin:0 0 6px;font-size:16px}
.fb-target{color:#667085;font-size:12.5px;margin-bottom:10px}
.fb-tag{display:flex;flex-direction:column;gap:6px;margin:10px 0}
.fb-tag label{display:flex;gap:8px;align-items:center;font-size:13.5px;padding:8px 10px;border:1px solid #e4e7ec;border-radius:8px;cursor:pointer}
.fb-tag label:has(input:checked){border-color:#1677ff;background:#f0f7ff}
.fb-note{width:100%;min-height:64px;padding:8px;border:1px solid #d0d5dd;border-radius:8px;box-sizing:border-box;font-size:13px;margin:10px 0;resize:vertical}
.fb-btns{display:flex;gap:8px;justify-content:flex-end;margin-top:12px}
.fb-btns button{padding:8px 18px}
.fb-btns .cancel{background:#fff;color:#344054;border:1px solid #d0d5dd}
.grouptabs{display:flex;gap:8px;flex-wrap:wrap;margin:4px 0 12px}
.gtab{padding:6px 14px;border-radius:18px;background:#fff;border:1px solid #d0d5dd;cursor:pointer;font-size:13px;color:#344054}
.gtab.active{background:#1677ff;color:#fff;border-color:#1677ff;font-weight:600}
.gtab .cnt{font-weight:700;margin-left:2px}
.msglist{max-height:220px;overflow-y:auto;background:#f8fafc;border:1px solid #eef2f7;border-radius:8px;padding:6px 10px;margin:4px 0}
.msg-line{padding:4px 0;border-bottom:1px dashed #e4e9f0;font-size:12.5px;line-height:1.55}
.msg-line:last-child{border-bottom:0}
.msg-line .msg-sender{color:#2563eb;font-weight:600;margin-right:4px}
.card{background:white;border:1px solid #e4e7ec;border-radius:12px;padding:16px;margin:12px 0}
.card-head{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-bottom:10px}
.actions{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:10px 0}
button{border:0;border-radius:8px;padding:8px 14px;background:#1677ff;color:#fff;cursor:pointer;font-size:13px}
button.secondary{background:#475467}button.stop{background:#d92d20}button.ghost{background:#fff;color:#475467;border:1px solid #d0d5dd}
button:disabled{background:#98a2b3;cursor:not-allowed;opacity:.7}
.toolbar-link{font-size:13px;text-decoration:none;color:#475467;border:1px solid #d0d5dd;border-radius:8px;padding:7px 12px;background:#fff}
input,select{padding:7px;border:1px solid #d0d5dd;border-radius:6px;font-size:13px}
.status-line{font-size:13px;line-height:1.7}
.ok{color:#067647}.bad{color:#b42318}
.group{display:flex;gap:10px;align-items:center;padding:9px 0;border-bottom:1px solid #f0f2f5}.group:last-child{border:0}
.group label{flex:1}.members{margin:8px 0 14px 28px}.member{display:grid;grid-template-columns:1fr auto 140px 240px;gap:8px;align-items:center;padding:5px 0}
.message{border-top:1px solid #f0f2f5;padding:12px 0}.message:first-child{border-top:0}.message-meta{color:#667085;font-size:13px}
.message img{display:block;max-width:420px;max-height:320px;margin-top:8px;border-radius:8px;border:1px solid #d0d5dd}
.attachment{margin-top:6px;font-size:13px}.candidate{border-left:3px solid #f79009;padding-left:10px}
.attachment-actions{margin-top:6px}.attachment-actions button{padding:5px 9px}.reject{background:#d92d20}
a{color:#175cd3}code{background:#f2f4f7;padding:2px 5px;border-radius:4px}
.footer{color:#98a2b3;font-size:12px;text-align:center;margin:18px 0}
</style></head><body>
<div class="header"><h1>微信客户需求采集器</h1></div>
<div class="muted" style="margin-bottom:14px">采集微信群中标记为“客户”的消息，自动识别需求并同步 Jira。</div>
<div class="card"><div id="status" class="status-line">正在读取微信状态…</div>
<div class="actions"><button class="ghost" id="backfillButton" onclick="backfill(this)">手动补抓近60天</button><button class="ghost" id="startWatchButton" onclick="startWatch()">开始实时监听</button><button class="ghost stop" id="stopWatchButton" onclick="stopWatch()">停止实时监听</button></div></div>
<div class="card"><div class="card-head"><h2>选择微信群</h2><button class="ghost" onclick="syncGroups()">同步群列表</button></div><div class="muted">勾选要监听的群，再为群成员标记“客户”身份。</div><div id="groups"></div></div>
<div class="card"><div class="card-head"><h2>Jira 工作人员账号库</h2></div><div class="muted">保存工作人员的 Jira 账号；同步群成员时按微信 ID 自动匹配。</div>
<div class="actions"><input id="staffName" placeholder="显示名，如 胡五亿"><input id="staffEmail" placeholder="Jira 邮箱"><button onclick="upsertStaffAccount()">保存账号</button><button class="secondary" onclick="importStaffAccounts()">从群映射导入</button><button class="secondary" onclick="applyStaffAccounts()">应用到所有群</button></div>
<div id="staffAccounts" class="muted">正在读取…</div></div>
<div class="card"><div class="card-head"><h2>识别出的需求</h2><a class="toolbar-link" href="/manual-import" target="_blank">附件人工匹配</a></div><div class="grouptabs" id="grouptabs"></div>
<div class="actions"><button class="secondary" onclick="selectAllSyncable()">全选可同步</button><button class="secondary" onclick="syncWechatFiles()">同步微信附件</button><button id="batchSyncButton" onclick="batchJiraSync(this)">批量同步选中（强制查重）</button><button class="ghost" id="familyToggle" onclick="toggleFamilyMode()">排序：按时间</button></div>
<div id="requirementsResults" class="muted">正在读取需求…</div></div>
<div class="card"><div class="card-head"><h2>最近采集结果</h2></div><div id="messages" class="muted">正在读取客户消息…</div></div>
<div class="footer">数据仅存本机 · <a href="/docs" target="_blank">API 文档</a></div>
<script>
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let retrievalState=null;
const statusEl=document.getElementById('status'),staffAccountsEl=document.getElementById('staffAccounts'),groupsEl=document.getElementById('groups'),messagesEl=document.getElementById('messages'),requirementsEl=document.getElementById('requirementsResults');
async function api(url,opt){const r=await fetch(url,opt);const data=await r.json();if(!r.ok)throw new Error(data.detail||JSON.stringify(data));return data}
async function loadStaffAccounts(){try{const rows=await api('/api/staff-accounts');staffAccountsEl.innerHTML=rows.length?rows.map(r=>`<div class="member"><span>${esc(r.display_name)}</span><span>${esc(r.jira_account)}</span><button class="secondary" onclick="deleteStaffAccount(${r.id})">删除</button></div>`).join(''):'暂无账号';}catch(e){staffAccountsEl.textContent=e.message}}
async function upsertStaffAccount(){try{const r=await api('/api/staff-accounts',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({display_name:staffName.value.trim(),jira_account:staffEmail.value.trim(),enabled:true})});staffName.value='';staffEmail.value='';await loadStaffAccounts()}catch(e){alert(e.message)}}
async function deleteStaffAccount(id){try{await api(`/api/staff-accounts/${id}`,{method:'DELETE'});await loadStaffAccounts()}catch(e){alert(e.message)}}
async function importStaffAccounts(){try{const r=await api('/api/staff-accounts/import-from-groups',{method:'POST'});alert(`导入完成：账号库共 ${r.total} 条群映射来源`);await loadStaffAccounts()}catch(e){alert(e.message)}}
async function applyStaffAccounts(){try{const r=await api('/api/staff-accounts/apply-to-groups',{method:'POST'});alert(`已应用到 ${r.applied} 个群成员缓存`);await loadGroups()}catch(e){alert(e.message)}}
async function loadStatus(){try{const s=await api('/api/wechat/status');retrievalState=s;const bridge=s.text_only_mode?'<span class="ok">文字模式（不处理图片/文件）</span>':(s.attachment_safe_mode?'<span class="ok">安全提醒模式：已自动入库，请点开微信附件（不自动点击微信）</span>':(s.desktop_bridge_ready?'<span class="ok">桌面桥接已连接</span>':(s.desktop_bridge_connected?'<span class="bad">桥接已连接但无法访问微信窗口</span>':'<span class="bad">桌面桥接未连接</span>')));const pending=s.text_only_mode?'':` · 桥接待处理：${s.desktop_bridge_pending_jobs||0}`;const bridgeError=s.desktop_bridge_last_error?`<div class="bad">${esc(s.desktop_bridge_last_error)}</div>`:'';statusEl.innerHTML=`<b class="${s.connected?'ok':'bad'}">${s.connected?'微信已连接':'微信未连接'}</b> · ${s.running?'实时监听中':'未实时监听'} · 账号：${esc(s.account_name||'-')} · 监听群：${s.watched_group_count} · 积压：${esc(s.backlog_count||0)} · 历史最大捕捉延迟：${esc(Math.round(s.max_capture_delay_seconds||0))} 秒 · 刷新：${esc(s.last_refresh_changed||0)} 更新 / ${esc(s.last_refresh_checked||0)} 检查 · ${bridge}${pending}${bridgeError}${s.last_error?`<div class="bad">${esc(s.last_error)}</div>`:''}`;updateWatchControls(s)}catch(e){statusEl.textContent=e.message}}
function showToast(message, isError){
  let bar=document.getElementById('toastBar');
  if(!bar){bar=document.createElement('div');bar.id='toastBar';bar.style.cssText='position:fixed;top:12px;right:12px;max-width:420px;padding:12px 16px;border-radius:8px;background:#1f2937;color:#fff;font-size:14px;z-index:9999;box-shadow:0 4px 16px rgba(0,0,0,.25);white-space:pre-wrap';document.body.appendChild(bar)}
  bar.style.background=isError?'#b91c1c':'#1f2937';bar.textContent=message;bar.style.display='block';
  clearTimeout(bar._timer);bar._timer=setTimeout(()=>{bar.style.display='none'},8000);
}
loadStaffAccounts();
async function loadGroups(){const gs=(await api('/api/groups')).filter(g=>g.wechat_group_id.endsWith('@chatroom'));groupsEl.innerHTML='';for(const g of gs){const box=document.createElement('div');box.innerHTML=`<div class="group"><input type="checkbox" ${g.enabled?'checked':''}><label><b>${esc(g.group_name)}</b><br><small>${esc(g.wechat_group_id)}</small></label><button class="secondary">设置成员角色</button></div><div class="members" hidden></div>`;const cb=box.querySelector('input');cb.onchange=async()=>{await api(`/api/groups/${g.id}/enabled`,{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:cb.checked})})};const memberBox=box.querySelector('.members');box.querySelector('button').onclick=async()=>{memberBox.hidden=!memberBox.hidden;if(memberBox.hidden||memberBox.dataset.loaded)return;const ms=await api(`/api/groups/${g.id}/members`);memberBox.innerHTML=ms.map(m=>`<div class="member"><span>${esc(m.display_name)}</span><button style="background:#fff;color:#667085;border:1px solid #ddd;padding:2px 6px;font-size:12px;cursor:pointer" onclick="renameMember(this)" data-id="${esc(m.wechat_member_id)}" data-name="${esc(m.display_name)}" data-role="${esc(m.role)}" data-jira="${esc(m.jira_account||'')}" data-gid="${g.id}">改昵称</button><select data-id="${m.wechat_member_id}" data-name="${esc(m.display_name)}" data-jira="${esc(m.jira_account||'')}"><option value="unknown" ${m.role==='unknown'?'selected':''}>未分类</option><option value="customer" ${m.role==='customer'?'selected':''}>客户</option><option value="internal" ${m.role==='internal'?'selected':''}>内部人员</option><option value="other" ${m.role==='other'?'selected':''}>其他</option></select><input data-id="${m.wechat_member_id}" data-name="${esc(m.display_name)}" data-role="${esc(m.role)}" data-jira="${esc(m.jira_account||'')}" value="${esc(m.jira_account||'')}" placeholder="ORBIS Consultant Jira 邮箱"></div>`).join('');memberBox.dataset.loaded='1';const saveMember=x=>api(`/api/groups/${g.id}/members`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({wechat_member_id:x.dataset.id,display_name:x.dataset.name,role:x.dataset.role||x.value,enabled:true,jira_account:x.dataset.jira||''})});memberBox.querySelectorAll('select').forEach(x=>{x.dataset.role=x.value;x.onchange=()=>{x.dataset.role=x.value;saveMember(x)}});memberBox.querySelectorAll('input[data-id]').forEach(x=>x.onchange=async()=>{x.dataset.jira=x.value.trim();if(x.value.trim()){await api('/api/staff-accounts',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({wechat_member_id:x.dataset.id,display_name:x.dataset.name,jira_account:x.value.trim(),enabled:true})});await loadStaffAccounts()}await saveMember(x)})};groupsEl.appendChild(box)}}
function retrievalUnavailableReason(){if(!retrievalState)return '';if(retrievalState.text_only_mode)return '当前 wxkey 桥接是文字模式，不会自动取回原图';if(retrievalState.attachment_safe_mode)return '安全提醒模式：请在微信中点开附件，系统会自动同步';if(!retrievalState.desktop_bridge_connected)return '附件桌面桥接未连接';if(!retrievalState.desktop_bridge_ready)return '附件桌面桥接已连接，但无法访问微信窗口';return ''}
async function retrieveAttachment(id){const reason=retrievalUnavailableReason();if(reason){showToast('无法取回原图：'+reason,true);return}try{await api(`/api/attachments/${id}/retrieve`,{method:'POST'});await loadMessages();await loadRequirements()}catch(e){alert(e.message)}}
const originalAction=a=>a.processing_status==='original_ready'?'原图已就绪':(a.processing_status==='processing'?'正在自动获取原图':'尚未取得原图');
async function decideAttachment(requirementId,attachmentId,state){try{await api(`/api/requirements/${requirementId}/attachment-links/${attachmentId}`,{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({state})});await loadRequirements()}catch(e){alert(e.message)}}
async function confirmPending(requirementId,decision){try{await api(`/api/requirements/${requirementId}/confirm-pending`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({decision})});await loadRequirements()}catch(e){alert(e.message)}}
async function uploadRequirementFile(input,requirementId){
  const file=input.files&&input.files[0];
  if(!file)return;
  input.disabled=true;
  try{
    const fd=new FormData();fd.append('file',file);
    const r=await fetch(`/api/requirements/${requirementId}/attachments/upload`,{method:'POST',body:fd});
    const data=await r.json();
    if(!r.ok)throw new Error(data.detail||JSON.stringify(data));
    if(data.match_status==='confirmed')showToast(`附件已自动匹配（置信度 ${Math.round((data.confidence||0)*100)}%）`);
    else if(data.suggested_native_match)showToast(`附件已保存；发现相似微信图片候选，置信度 ${Math.round((data.suggested_native_match.confidence||0)*100)}%`);
    else showToast('附件已保存到当前需求');
    await loadRequirements();
  }catch(e){alert('附件上传失败：'+e.message)}
  finally{input.disabled=false;input.value=''}
}
function formatBytes(n){if(!n&&n!==0)return '';const u=['B','KB','MB','GB'];let i=0,v=Number(n);while(v>=1024&&i<u.length-1){v/=1024;i++}return `${v.toFixed(i?1:0)}${u[i]}`}
function imageBody(a,label){if(a.processing_status==='pending_capture')return `<div class="muted">图片元数据已入库，原图待微信缓存补抓。${a.width&&a.height?`尺寸 ${esc(a.width)}×${esc(a.height)} · `:''}${a.file_size?formatBytes(a.file_size)+' · ':''}MD5 ${esc(a.source_md5||'-')}</div>`;const reason=retrievalUnavailableReason();const badge=reason?(reason.startsWith('安全提醒')?'附件未同步':'桥接未连接'):'';if(a.download_url)return `<a href="${a.download_url}" target="_blank"><img src="${a.download_url}" alt="${label}" loading="lazy"></a><div class="muted">${a.is_original?'原图':a.processing_status==='thumbnail_ready'?'低清缩略图':'已同步附件'} · ${a.width&&a.height?`尺寸 ${esc(a.width)}×${esc(a.height)} · `:''}${a.file_size?formatBytes(a.file_size)+' · ':''}OCR：${esc(a.ocr_text||'尚未识别')}</div>`;return `<div class="muted">附件未同步，另存到 manual_attachments 后可在「附件人工匹配」中关联。${esc(a.processing_status||'pending')} · ${esc(originalAction(a))} <button class="secondary" disabled title="安全提醒模式：另存附件后自动关联">附件未同步</button></div>`}
function attachmentView(r,a,candidate){const context=`<div class="muted">来自 ${esc(a.sender_name||r.user_name)}：${esc(a.message_content||'')}</div>`;const evidence=`<div class="muted">${candidate?'候选':'已确认'} · ${esc(a.link_reason||'')} · 置信度 ${esc(a.link_confidence||0)}</div>`;let body='';if(String(a.mime_type||'').startsWith('image/')||a.attachment_type==='image')body=imageBody(a,'需求关联截图');else if(a.download_url)body=`<a href="${a.download_url}" target="_blank">打开关联文件：${esc(a.file_name||'附件')}</a>`;else body=`<div class="muted">附件 ${esc(a.file_name||'未命名')} · ${esc(a.processing_status||'pending')} <button class="secondary" onclick="retrieveAttachment(${a.id})">从微信窗口取回</button></div>`;const actions=candidate?`<div class="attachment-actions"><button onclick="decideAttachment(${r.id},${a.id},'confirmed')">确认关联</button><button class="reject" onclick="decideAttachment(${r.id},${a.id},'rejected')">移除候选</button></div>`:'';return `<div class="attachment ${candidate?'candidate':''}">${context}${body}${evidence}${actions}</div>`}
const selectedReqIds=new Set();
let groupByFamily = localStorage.getItem('groupByFamily')!=='0';
let groupTab = localStorage.getItem('mi_groupTab')||'';
function setGroupTabIdx(i){groupTab=(i<0?'':(window.__groupList||[])[i]||'');localStorage.setItem('mi_groupTab',groupTab);loadRequirements()}
function updateFamilyToggle(){const b=document.getElementById('familyToggle');if(b)b.textContent=groupByFamily?'排序：按问题族聚簇（点击改回时间序）':'排序：按时间（点击按问题族聚簇）';}
function toggleFamilyMode(){groupByFamily=!groupByFamily;localStorage.setItem('groupByFamily',groupByFamily?'1':'0');updateFamilyToggle();loadRequirements()}
async function loadRequirements(){
  [...document.querySelectorAll('.req-check')].forEach(i=>i.checked?selectedReqIds.add(Number(i.value)):selectedReqIds.delete(Number(i.value)));
  try{
    const rs=await api('/api/requirements?include_attachments=true'+(groupByFamily?'&group_by_family=true':''));
    // 描述/备注里的 "#内部ID" 引用（待确认、归并理由、查重说明）渲染时换算成连续单号
    const idToNum=Object.fromEntries(rs.map(r=>[r.id,r.ticket_number]));
    const clusterSizeMap=Object.fromEntries(rs.map(r=>[r.family_root_id, r.cluster_size||1]));
    const fixRefs=t=>String(t??'').replace(/#([0-9]+)/g,(m,id,off,str)=>{if(off>0&&str[off-1]==='单')return m;return idToNum[Number(id)]?`#${idToNum[Number(id)]}`:m});
    // 2026-11：群页签——每个监听群一个“文件夹”，点开只看该群；默认全部（时间序）
    const groupCounts={};rs.forEach(r=>{const g=r.group_name||'-';groupCounts[g]=(groupCounts[g]||0)+1});
    window.__groupList=Object.keys(groupCounts).sort();
    const gt=document.getElementById('grouptabs');
    if(gt){gt.innerHTML=`<button class="gtab ${groupTab===''?'active':''}" onclick="setGroupTabIdx(-1)">全部（${rs.length}）</button>`+window.__groupList.map((g,i)=>`<button class="gtab ${groupTab===g?'active':''}" onclick="setGroupTabIdx(${i})">${esc(g)}（${groupCounts[g]||0}）</button>`).join('');}
    const shown=groupTab?rs.filter(r=>(r.group_name||'-')===groupTab):rs;
    const active=shown.filter(r=>!['noise','confirmation','user_error'].includes(r.requirement_type));
    const excluded=shown.filter(r=>['noise','confirmation','user_error'].includes(r.requirement_type));
    requirementsEl.innerHTML=active.map(r=>{
      let jira=' · 未同步 JIRA';
      if(['noise','confirmation','user_error'].includes(r.requirement_type)||r.status==='pending_review'){
        jira=' · 暂不自动同步 JIRA';
      }else if(r.jira?.jira_key){
        jira=` · <a href="${esc(r.jira.jira_url||'#')}" target="_blank">${esc(r.jira.jira_key)}</a>${r.jira.jira_status?` / ${esc(r.jira.jira_status)}`:''}`;
      }else if(r.jira){
        jira=` · JIRA ${esc(r.jira.status)}${r.jira.last_error?`<div class="bad">${esc(r.jira.last_error)}</div>`:''}`;
      }

      let obsidian='';
      if(r.status_update){
        obsidian+=` · 状态识别：${esc(r.status_update.status_label)}（${esc(r.status_update.state)}）`;
        if(r.status_update.last_error)obsidian+=`<div class="bad">${esc(r.status_update.last_error)}</div>`;
      }
      if(r.obsidian){
        obsidian+=` · Obsidian ${esc(r.obsidian.status)}`;
        if(r.obsidian.last_error)obsidian+=`<div class="bad">${esc(r.obsidian.last_error)}</div>`;
      }

      const typeLabel={requirement_candidate:'正式需求候选',consultation:'咨询',confirmation:'确认',noise:'噪音',user_error:'操作问题'}[r.requirement_type]||r.requirement_type;const direction=r.category_label||r.category||'新需求';
      const missing=(r.missing_information||[]).join('、')||'无';
      const replies=(r.internal_reply_ids||[]).length;
      const fmtLine=m=>`<div class="msg-line"><span class="msg-sender">${esc(m.sender_name)}：</span>${esc(m.content)}</div>`;
      const sourceHtml=(r.source_messages||[]).map(fmtLine).join('');
      const replyHtml=(r.internal_replies||[]).map(fmtLine).join('');
      const syncable=!['noise','confirmation','user_error'].includes(r.requirement_type)&&r.status!=='pending_review';const check=syncable?`<input type="checkbox" class="req-check" value="${r.id}" ${selectedReqIds.has(r.id)?'checked':''} title="勾选后可批量建单（服务端强制查重）"> `:'';
      return `<div class="message"><div class="message-meta">${check}需求单 #${r.ticket_number} · ${esc(r.user_name)}${clusterSizeMap[r.family_root_id]>1?` · <span style="color:#2563eb">同簇 ${clusterSizeMap[r.family_root_id]} 条</span>`:''} · 来源:${esc(r.group_name||'-')} · 首次提出 ${esc(r.first_reported_at||r.requirement_date)} · 最近活动 ${esc(r.last_activity_at||r.requirement_date)}${jira}${obsidian}</div><div><b>${esc(fixRefs(r.problem_description))}</b></div>${(()=>{const rel=r.related_requirement_id;if(!rel||['user_error'].includes(r.requirement_type))return '';const alive=idToNum[rel];const mergeBtn=alive?`<button onclick="confirmPending(${r.id},'merge')">归并到 需求单 #${idToNum[rel]}</button> `:'';return `<div style="margin:4px 0">${mergeBtn}<button class="secondary" onclick="unlinkRelated(${r.id})">${alive?'断开关联，独立处理':'原单已删除，断开关联'}</button></div>`})()}<div class="muted">类型：${esc(typeLabel)} · 内部ID ${r.id} · 方向：${esc(direction)} / Jira：${esc(r.jira_issue_type)} · 紧急度：${esc(r.urgency)} · ${esc(r.factory)} · ${esc(r.department)} · 置信度 ${esc(r.confidence)} · 归并/活动 ${esc(r.merge_count||0)} 次 · 内部回复 ${replies} 条</div>${syncable?`<button class="secondary" onclick="markUserError(${r.id})">标记操作问题</button> `:''}<label class="secondary" style="display:inline-flex;align-items:center;gap:4px;cursor:pointer">上传附件<input type="file" hidden onchange="uploadRequirementFile(this,${r.id})"></label> <button class="ghost" style="border:1px solid #d0d5dd;color:#344054" onclick="feedbackModal(${r.id},'${esc(r.user_name)} #${r.ticket_number}')">识别反馈</button> <div class="muted">原始触发：${esc(fixRefs(r.trigger_text||r.problem_description))} · 待补信息：${esc(missing)} · 来源客户消息：${esc((r.source_message_ids||[]).length)}</div>${sourceHtml?`<div class="muted" style="margin-top:6px">客户原话（${r.source_messages.length} 条，按时间）：</div><div class="msglist">${sourceHtml}</div>`:''}${replyHtml?`<div class="muted" style="margin-top:6px">内部回复（${r.internal_replies.length} 条）：</div><div class="msglist">${replyHtml}</div>`:''}${r.merge_reason?`<div class="muted">归并理由：${esc(fixRefs(r.merge_reason))}</div>`:''}${(r.attachments||[]).length?`<div class="muted" style="margin-top:4px">📎 附件 ${r.attachments.length} 个</div>${r.attachments.slice(0,8).map(a=>attachmentView(r,a,false)).join('')}${r.attachments.length>8?`<div class="muted">…等共 ${r.attachments.length} 个附件</div>`:''}`:''}${(r.attachment_candidates||[]).length?`<div class="muted" style="margin-top:4px">候选附件 ${r.attachment_candidates.length} 个</div>${r.attachment_candidates.slice(0,4).map(a=>attachmentView(r,a,true)).join('')}`:''}</div>`;
    }).join('')||'暂无识别出的需求';
    if(excluded.length){
      const exHtml=excluded.map(r=>`<div class="message" style="opacity:.65"><div class="message-meta">需求单 #${r.ticket_number} · ${esc(r.user_name)} · ${esc(r.requirement_type==='user_error'?'操作问题':r.requirement_type)}</div><div>${esc(r.problem_description.length>60?r.problem_description.slice(0,60)+'…':r.problem_description)}</div><button class="secondary" onclick="restoreRequirement(${r.id})">恢复为需求</button></div>`).join('');
      requirementsEl.innerHTML+=`<div style="margin:12px 0 4px;font-weight:bold;color:#6b7280">已排除 · 不参与建单（${excluded.length} 条）</div>`+exHtml;
    }
  }catch(e){requirementsEl.textContent=e.message}
}
async function loadMessages(){try{const ms=await api('/api/messages?include_attachments=false');messagesEl.innerHTML=ms.slice(0,100).map(m=>{const mentions=(m.mentioned_names||[]).join('、')||'无';const decision=m.requirement_evaluation?'进入需求判断':`未进入：${m.evaluation_reason||'未判定'}`;return `<div class="message"><div class="message-meta">${esc(m.sender_name)}（${esc(m.sender_role)}） · ${esc(m.message_time)} · 艾特：${esc(mentions)} · ${esc(m.mention_status)} · ${esc(decision)}</div><div>${esc(m.content)}</div></div>`}).join('')||'暂无消息'}catch(e){messagesEl.textContent=e.message}}
async function startWatch(){try{const r=await api('/api/wechat/start',{method:'POST'});alert('实时监听已启动');await loadStatus()}catch(e){alert(e.message)}}
async function stopWatch(){try{const r=await api('/api/wechat/stop',{method:'POST'});alert('实时监听已停止');await loadStatus()}catch(e){alert(e.message)}}
function updateWatchControls(status){const running=!!status.running;const connected=!!status.connected;const startBtn=document.getElementById('startWatchButton');const stopBtn=document.getElementById('stopWatchButton');if(startBtn)startBtn.style.display=(running||!connected)?'none':'';if(stopBtn)stopBtn.style.display=running?'':'none'}
let fbReqId=null;
function feedbackModal(id,who){fbReqId=id;document.getElementById('fbWho').textContent=who||'';document.getElementById('fbNote').value='';document.getElementById('fbOverlay').style.display='flex'}
function fbClose(){document.getElementById('fbOverlay').style.display='none'}
async function fbSubmit(){
  const tag=document.querySelector('input[name="fbtag"]:checked').value;
  const note=document.getElementById('fbNote').value.trim();
  try{await api(`/api/requirements/${fbReqId}/feedback`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({tag,note})});
  fbClose();alert('反馈已提交，谢谢！')}
  catch(e){alert('提交失败：'+e.message)}
}
async function renameMember(btn){
  const v=prompt('请输入该成员的显示昵称（群内消息发送人与历史需求“提出人”将一并更新）：', btn.dataset.name||'');
  if(!v||!v.trim())return;
  await api(`/api/groups/${btn.dataset.gid}/members`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({wechat_member_id:btn.dataset.id,display_name:v.trim(),role:btn.dataset.role||'unknown',enabled:true,jira_account:btn.dataset.jira||''})});
  await loadGroups();await loadRequirements();
}
async function syncGroups(){try{const r=await api('/api/wechat/sync',{method:'POST'});alert(`已同步 ${r.groups} 个群、${r.members} 位成员`);await loadGroups();await loadStatus()}catch(e){alert(e.message)}}
async function backfill(button){
  const oldText=button.textContent;
  button.disabled=true;
  button.textContent='补抓中...';
  try{
    const r=await api('/api/wechat/backfill',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({days:60,limit:10000})});
    if(r.ok===false){alert(r.reason||'补抓未执行');}else{alert(`补抓完成：${r.groups} 个群、${r.messages} 条新消息${r.duplicates?`，跳过已存在 ${r.duplicates} 条`:''}`);}
    await loadGroups();
    await loadStatus();
    await loadMessages();
    await loadRequirements();
  }catch(e){
    alert(`补抓失败：${e.message}`);
  }finally{
    button.disabled=false;
    button.textContent=oldText;
  }
}
async function restoreRequirement(id){
  try{
    const r=await api(`/api/requirements/${id}/restore`,{method:'POST'});
    showToast(`需求 #${id} 已恢复为需求候选`);
    await loadRequirements();
  }catch(e){showToast('恢复失败：'+e.message,true)}
}
async function unlinkRelated(id){
  try{
    const r=await api(`/api/requirements/${id}/unlink`,{method:'POST'});
    showToast('已解除关联，转为独立需求');
    await loadRequirements();
  }catch(e){showToast('解除失败：'+e.message,true)}
}
async function markUserError(id){
  try{
    const r=await api(`/api/requirements/${id}/mark-user-error`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({})});
    showToast(`需求 #${id} 已标记为操作问题${r.jira_key?`，Jira 单 ${r.jira_key} 已删除`:''}${r.jira_delete_error?`（删除失败：${r.jira_delete_error}）`:''}`, Boolean(r.jira_delete_error));
    await loadRequirements();
  }catch(e){showToast('标记失败：'+e.message,true)}
}
async function syncWechatFiles(){
  try{
    const r=await api('/api/attachments/sync-wechat-files',{method:'POST'});
    showToast(`微信附件同步完成：入库 ${r.imported}，未匹配 ${r.unmatched}${r.group_files_error ? "，错误：" + r.group_files_error : ""}${r.ok === false ? "，同步失败" : ""}`);
    await loadRequirements();
  }catch(e){showToast('同步失败：'+e.message,true)}
}
function selectAllSyncable(){document.querySelectorAll('.req-check').forEach(i=>i.checked=true)}
let batchArmed=false,batchArmTimer=null;
async function batchJiraSync(button){
  [...document.querySelectorAll('.req-check')].forEach(i=>i.checked?selectedReqIds.add(Number(i.value)):selectedReqIds.delete(Number(i.value)));
  const ids=[...selectedReqIds];
  if(!ids.length){showToast('请先勾选要建单的需求（列表每行前的复选框）',true);return}
  // 两步确认：第一次点击进入待确认状态，5 秒内再点执行
  if(!batchArmed){
    batchArmed=true;button.textContent=`再点一次确认同步 ${ids.length} 条`;
    batchArmTimer=setTimeout(()=>{batchArmed=false;button.textContent='批量同步选中（强制查重）'},5000);
    showToast(`已选中 ${ids.length} 条。确认无误请再点一次按钮执行。`);return}
  batchArmed=false;clearTimeout(batchArmTimer);button.textContent='批量同步选中（强制查重）';button.disabled=true;
  showToast(`开始同步 ${ids.length} 条（服务端强制查重中）…`);
  try{
    const r=await api('/api/requirements/jira/batch',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({requirement_ids:ids})});
    const dups=(r.results||[]).filter(x=>x.action==='duplicate');
    const dupText=dups.map(x=>`#${x.requirement_id} → ${x.existing_jira_key||('Ticket #'+x.existing_requirement_id)}（${Number(x.score).toFixed(2)}）`).join('、');
    showToast(`批量建单完成：成功 ${r.synced}，查重跳过 ${r.duplicates_skipped}${dupText?`：${dupText}`:''}，其他跳过 ${r.skipped}，失败 ${r.failed}`, r.failed>0);
    selectedReqIds.clear();await loadRequirements();
  }catch(e){showToast('同步失败：'+e.message,true)}
  finally{button.disabled=false}
}
updateFamilyToggle();loadStatus();loadGroups();loadRequirements();loadMessages();setInterval(loadStatus,30000);setInterval(loadRequirements,30000);setInterval(loadMessages,30000);
</script>
<div class="fb-overlay" id="fbOverlay" onclick="if(event.target===this)fbClose()">
<div class="fb-box">
<h3>识别反馈</h3>
<div class="fb-target muted" id="fbWho"></div>
<div class="fb-tag">
<label><input type="radio" name="fbtag" value="split" checked>应拆未拆（多条需求混在一条）</label>
<label><input type="radio" name="fbtag" value="merge">不该合并（误并入其他单）</label>
<label><input type="radio" name="fbtag" value="owner">提单人显示错误</label>
<label><input type="radio" name="fbtag" value="attachment">附件错配/缺失</label>
<label><input type="radio" name="fbtag" value="other">其他问题</label>
</div>
<textarea class="fb-note" id="fbNote" placeholder="补充说明（可留空）"></textarea>
<div class="fb-btns"><button class="cancel" onclick="fbClose()">取消</button><button onclick="fbSubmit()">提交反馈</button></div>
</div></div>
</body></html>"""


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/groups", response_model=GroupRead)
def create_group(payload: GroupCreate, db: Session = Depends(get_db)):
    group = db.scalar(select(Group).where(Group.wechat_group_id == payload.wechat_group_id))
    if group is None:
        group = Group(**payload.model_dump())
        db.add(group)
    else:
        for key, value in payload.model_dump().items():
            setattr(group, key, value)
    db.commit(); db.refresh(group)
    return group


@app.get("/api/groups", response_model=list[GroupRead])
def list_groups(db: Session = Depends(get_db)):
    return list(db.scalars(select(Group).order_by(Group.group_name)).all())


@app.patch("/api/groups/{group_id}/enabled", response_model=GroupRead)
def set_group_enabled(group_id: int, payload: GroupEnable, db: Session = Depends(get_db)):
    group = db.get(Group, group_id)
    if group is None:
        raise HTTPException(404, "group not found")
    group.enabled = payload.enabled
    db.commit(); db.refresh(group)
    return group


@app.post("/api/groups/{group_id}/members", response_model=MemberRead)
def add_member(group_id: int, payload: MemberCreate, db: Session = Depends(get_db)):
    if not db.get(Group, group_id):
        raise HTTPException(404, "group not found")
    member = db.scalar(select(GroupMember).where(GroupMember.group_id == group_id, GroupMember.wechat_member_id == payload.wechat_member_id))
    role_changed = member is not None and member.role != payload.role
    old_role = member.role if member is not None else None
    if member is None:
        member = GroupMember(group_id=group_id, **payload.model_dump()); db.add(member)
    else:
        for key, value in payload.model_dump().items(): setattr(member, key, value)
    db.commit(); db.refresh(member)

    # ===== 角色变更追溯：及时修正该成员此前被识别的需求 =====
    # 客户→内部：他提出的“需求”实为内部人员的操作问题/沟通，标记并移出建单流程
    # 内部→客户：此前被误标为操作问题的恢复为需求候选
    # unknown → internal/customer 也是纠错路径：unknown 期间可能已经生成了
    # 带默认客户语义的需求，必须在改成权威角色时立即追溯。
    if role_changed and old_role in {"unknown", "customer", "internal"}:
        from .services import sweep_requirements_on_role_change
        sweep_requirements_on_role_change(db, group_id, payload.wechat_member_id,
                                         old_role, payload.role, payload.display_name)
    return member


@app.get("/api/groups/{group_id}/members", response_model=list[MemberRead])
def list_members(group_id: int, db: Session = Depends(get_db)):
    return list(db.scalars(select(GroupMember).where(GroupMember.group_id == group_id).order_by(GroupMember.display_name)).all())


@app.get("/api/staff-accounts", response_model=list[JiraStaffAccountRead])
def list_staff_accounts(db: Session = Depends(get_db)):
    return list(db.scalars(select(JiraStaffAccount).order_by(JiraStaffAccount.display_name)).all())


@app.put("/api/staff-accounts", response_model=JiraStaffAccountRead)
def upsert_staff_account(payload: JiraStaffAccountUpsert, db: Session = Depends(get_db)):
    """Create or update a central staff account, preferentially by WeChat ID."""
    row = None
    if payload.wechat_member_id:
        row = db.scalar(select(JiraStaffAccount).where(JiraStaffAccount.wechat_member_id == payload.wechat_member_id))
    if row is None:
        group_member = db.scalar(select(GroupMember).where(GroupMember.display_name == payload.display_name))
        member_id = payload.wechat_member_id or (group_member.wechat_member_id if group_member else "")
        row = db.scalar(select(JiraStaffAccount).where(JiraStaffAccount.wechat_member_id == member_id))
    if row is None:
        group_member = db.scalar(select(GroupMember).where(GroupMember.display_name == payload.display_name))
        member_id = payload.wechat_member_id or (group_member.wechat_member_id if group_member else "")
        row = JiraStaffAccount(
            wechat_member_id=member_id,
            display_name=payload.display_name,
            jira_account=payload.jira_account,
            enabled=payload.enabled,
        )
        db.add(row); db.flush()
    row.display_name = payload.display_name
    row.jira_account = payload.jira_account
    row.enabled = payload.enabled
    row.wechat_member_id = payload.wechat_member_id or row.wechat_member_id
    db.commit(); db.refresh(row)
    return row


@app.post("/api/staff-accounts/import-from-groups")
def import_staff_accounts_from_groups(db: Session = Depends(get_db)):
    """Seed the central directory from existing per-group mappings."""
    imported = updated = 0
    members = list(db.scalars(select(GroupMember).where(GroupMember.jira_account != "")).all())
    for member in members:
        row = db.scalar(select(JiraStaffAccount).where(JiraStaffAccount.wechat_member_id == member.wechat_member_id))
        if row is None:
            row = JiraStaffAccount(wechat_member_id=member.wechat_member_id)
            db.add(row); imported += 1
        row.display_name = member.display_name
        row.jira_account = member.jira_account
        row.enabled = True
        db.flush()
    db.commit()
    return {"imported": imported, "total": len(members)}


@app.post("/api/staff-accounts/apply-to-groups")
def apply_staff_accounts_to_groups(db: Session = Depends(get_db)):
    """Copy central accounts into per-group cache fields for visibility."""
    accounts = {row.wechat_member_id: row for row in db.scalars(select(JiraStaffAccount)).all() if row.wechat_member_id}
    applied = 0
    members = list(db.scalars(select(GroupMember)).all())
    for member in members:
        row = accounts.get(member.wechat_member_id)
        if row and member.jira_account != row.jira_account:
            member.jira_account = row.jira_account
            applied += 1
    db.commit()
    return {"applied": applied, "accounts": len(accounts)}


@app.delete("/api/staff-accounts/{account_id}")
def delete_staff_account(account_id: int, db: Session = Depends(get_db)):
    row = db.get(JiraStaffAccount, account_id)
    if row is None:
        raise HTTPException(404, "staff account not found")
    db.delete(row); db.commit()
    return {"deleted": account_id}


@app.post("/api/messages", response_model=MessageRead)
async def receive_message(payload: MessageIn, db: Session = Depends(get_db)):
    message, _ = await ingest_message(db, payload)
    group = db.get(Group, message.group_id)
    return {
        "id": message.id,
        "source_message_id": message.source_message_id,
        "group_name": group.group_name if group else payload.group_name,
        "sender_name": message.sender_name,
        "sender_role": message.sender_role,
        "content": message.content,
        "message_type": message.message_type,
        "message_time": _display_time(message.message_time),
        "created_at": _display_time(message.created_at),
        "attachments": [_attachment_payload(item) for item in message.attachments],
        "parse_status": message.parse_status,
        "mentioned_names": _json_list(message.mentioned_names),
        "mentioned_member_ids": _json_list(message.mentioned_member_ids),
        "mentioned_roles": _json_list(message.mentioned_roles),
        "mention_status": message.mention_status,
        "requirement_evaluation": message.requirement_evaluation,
        "evaluation_reason": message.evaluation_reason,
        "capture_delay_seconds": message.capture_delay_seconds,
        "message_time_missing": message.message_time_missing,
        "message_time_note": message.message_time_note,
    }


@app.get("/api/messages", response_model=list[MessageRead])
def list_messages(
    group_id: int | None = None,
    customer_only: bool = False,
    include_attachments: bool = True,
    db: Session = Depends(get_db),
):
    query = select(WechatMessage, Group.group_name).join(Group, Group.id == WechatMessage.group_id).order_by(WechatMessage.message_time.desc())
    if group_id is not None: query = query.where(WechatMessage.group_id == group_id)
    if customer_only: query = query.where(WechatMessage.sender_role == "customer")
    rows = db.execute(query.limit(5000)).all()
    return [{
        "id": message.id,
        "source_message_id": message.source_message_id,
        "group_name": group_name,
        "sender_name": message.sender_name,
        "sender_role": message.sender_role,
        "content": message.content,
        "message_type": message.message_type,
        "message_time": _display_time(message.message_time),
        "created_at": _display_time(message.created_at),
        "attachments": [_attachment_payload(item) for item in message.attachments]
        if include_attachments else [],
        "parse_status": message.parse_status,
        "mentioned_names": _json_list(message.mentioned_names),
        "mentioned_member_ids": _json_list(message.mentioned_member_ids),
        "mentioned_roles": _json_list(message.mentioned_roles),
        "mention_status": message.mention_status,
        "requirement_evaluation": message.requirement_evaluation,
        "evaluation_reason": message.evaluation_reason,
        "capture_delay_seconds": message.capture_delay_seconds,
        "message_time_missing": message.message_time_missing,
        "message_time_note": message.message_time_note,
    } for message, group_name in rows]


@app.get("/api/attachments/{attachment_id}")
def download_attachment(attachment_id: int, db: Session = Depends(get_db)):
    attachment = db.get(WechatAttachment, attachment_id)
    if attachment is None or not attachment.local_path:
        raise HTTPException(404, "附件尚未落盘")
    path = Path(attachment.local_path).resolve()
    root = Path(get_settings().attachment_storage_dir).resolve()
    if root not in path.parents:
        raise HTTPException(403, "非法附件路径")
    if not path.is_file():
        raise HTTPException(404, "附件文件不存在")
    return FileResponse(
        path,
        media_type=attachment.mime_type or "application/octet-stream",
        filename=attachment.file_name or path.name,
    )


@app.post("/api/attachments/{attachment_id}/retrieve")
def retrieve_attachment(attachment_id: int, db: Session = Depends(get_db)):
    """Create a durable task for the interactive desktop bridge."""
    if bridge_status(db)["text_only_mode"]:
        raise HTTPException(
            503,
            "当前 wxkey 桥接是文字模式，原图自动取回未启用；需启动附件桌面桥接或改用企微会话存档 API",
        )
    try:
        return enqueue_attachment(db, attachment_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


def _bridge_auth(x_desktop_bridge_token: str | None = Header(default=None)) -> None:
    try:
        authorize_bridge(x_desktop_bridge_token)
    except PermissionError as exc:
        raise HTTPException(401, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc


@app.post("/api/desktop-bridge/heartbeat")
def desktop_bridge_heartbeat(
    payload: DesktopBridgeHeartbeat,
    _: None = Depends(_bridge_auth),
    db: Session = Depends(get_db),
):
    return heartbeat(db, payload)


@app.get("/api/desktop-bridge/jobs/next")
def desktop_bridge_next_job(
    _: None = Depends(_bridge_auth),
    db: Session = Depends(get_db),
):
    job = lease_next_job(db)
    if job is None:
        return Response(status_code=204)
    return job


@app.post("/api/desktop-bridge/jobs/{job_id}/complete")
def desktop_bridge_complete(
    job_id: int,
    payload: DesktopBridgeJobComplete,
    _: None = Depends(_bridge_auth),
    db: Session = Depends(get_db),
):
    try:
        return complete_job(db, wechat_connector, job_id, payload.lease_token, payload.staged_name)
    except PermissionError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/desktop-bridge/jobs/{job_id}/fail")
def desktop_bridge_fail(
    job_id: int,
    payload: DesktopBridgeJobFail,
    _: None = Depends(_bridge_auth),
    db: Session = Depends(get_db),
):
    try:
        return fail_job(db, job_id, payload.lease_token, payload.error_message)
    except PermissionError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.get("/api/requirements", response_model=list[RequirementRead])
def list_requirements(include_attachments: bool = True, group_by_family: bool = True,
                      db: Session = Depends(get_db)):
    # 单一统一列表：全部需求都在（含操作问题/噪音/确认语，界面灰显标注、不进 Jira），
    # 避免“标记后消失、要切开关才能看到”的割裂操作
    rows = list(db.scalars(select(Requirement).order_by(Requirement.requirement_date.desc())).all())
    ctx_ids = {row.context_id for row in rows}
    group_names = (
        dict(db.execute(
            select(MessageContext.id, Group.group_name)
            .join(Group, Group.id == MessageContext.group_id)
            .where(MessageContext.id.in_(ctx_ids))
        ).all()) if ctx_ids else {}
    )
    result = []
    # 问题族聚簇（并查集）：related 链 + 同业务实体 两种信号归为同簇，
    # 同簇相邻展示方便人工核对归并；簇按最新活动时间排序（活跃簇靠前），
    # 簇内按固定单号升序（最早的单在前）
    from app.entities import extract_entities

    parent = {r.id: r.id for r in rows}

    def _find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a, b):
        parent[_find(a)] = _find(b)

    # 信号一：related 链
    for r in rows:
        if r.related_requirement_id and r.related_requirement_id in parent:
            _union(r.id, r.related_requirement_id)
    # 信号二：同业务实体（工单号/物料号/JOB名/库位 任一相同）
    seen_entities = {}
    for r in rows:
        for etype, values in extract_entities(r.problem_description).items():
            for value in values:
                key = (etype, value)
                if key in seen_entities:
                    _union(seen_entities[key], r.id)
                else:
                    seen_entities[key] = r.id

    clusters = {}
    for r in rows:
        clusters.setdefault(_find(r.id), []).append(r)

    def _family_display_root(members: list[Requirement]) -> int:
        """选择业务根问题，而不是并查集内部代表。

        related 链的语义是 child.related_requirement_id -> root；实体聚类没有父链时，
        用最早单号/最早时间作为根。这样无论并查集代表是谁，根问题都稳定排第一。
        """
        member_ids = {m.id for m in members}
        candidates = [m for m in members if m.related_requirement_id is None or m.related_requirement_id not in member_ids]
        candidates = candidates or members
        return min(
            candidates,
            key=lambda m: (m.ticket_number if m.ticket_number is not None else 10**12,
                           m.requirement_date, m.id),
        ).id

    family_roots = {root_id: _family_display_root(members)
                    for root_id, members in clusters.items()}
    fam_latest = {root_id: max(m.requirement_date for m in members)
                  for root_id, members in clusters.items()}
    ordered_roots = sorted(clusters, key=lambda root_id: fam_latest[root_id], reverse=True)
    order_rows = []
    cluster_size = {}
    # 2026-11：默认严格时间序（单号顺序 = 页面顺序，杜绝跳号观感）；
    # 人工核对归并时可传 group_by_family=true 切换“同簇相邻”模式。
    # 两种模式下簇徽标（同簇 N 条）与归并按钮都保留。
    # 2026-11：GET 只读。链式 related 的落库归一化移至写路径
    # （_normalize_related_links），此处仅在内存中解析根，
    # 保证响应内 related 指向族根、归并按钮可用，且读接口零副作用。
    for root in ordered_roots:
        display_root = family_roots[root]
        members = clusters[root]
        cluster_size[root] = len(members)
        for m in members:
            if m.id != display_root and m.related_requirement_id != display_root:
                m.related_requirement_id = display_root  # 仅内存对象，随请求结束丢弃
        # 根问题永远排在子问题前面；子问题仍按时间/单号升序。
        members = sorted(
            members,
            key=lambda m: (
                0 if m.id == display_root else 1,
                m.requirement_date,
                m.ticket_number if m.ticket_number is not None else 10**12,
                m.id,
            ),
        )
        if group_by_family:
            order_rows.extend(members)
    if not group_by_family:
        order_rows = rows
    # 固定单号：读创建时分配的 ticket_number 列，永不漂移；
    # 无单号的行（测试直插等）按时间补在最大号之后
    numbered = {r.id: r.ticket_number for r in rows if r.ticket_number is not None}
    next_fallback = (max(numbered.values()) if numbered else 0) + 1
    for row in sorted((r for r in rows if r.ticket_number is None),
                      key=lambda r: (r.requirement_date, r.id)):
        numbered[row.id] = next_fallback
        next_fallback += 1
    for row in order_rows:
        source_ids = _json_list(row.source_message_ids)
        reply_ids = _json_list(row.internal_reply_ids)
        source_messages = list(db.scalars(select(WechatMessage).where(WechatMessage.source_message_id.in_(source_ids))).all()) if source_ids else []
        internal_replies = list(db.scalars(select(WechatMessage).where(WechatMessage.source_message_id.in_(reply_ids))).all()) if reply_ids else []
        result.append({
            **{
                "ticket_number": numbered[row.id],
                "group_name": group_names.get(row.context_id, ""),
                "family_root_id": family_roots[_find(row.id)],
                "is_family_root": row.id == family_roots[_find(row.id)],
                **{
                    key: getattr(row, key)
                for key in (
                    "id", "context_id", "problem_description", "factory",
                    "department", "user_name", "confidence", "status",
                    "requirement_type", "category", "jira_issue_type", "urgency", "trigger_text",
                    )
                },
            },
            "requirement_date": _display_time(row.requirement_date),
            "category_label": category_label(row.category),
            "internal_contacts": wechat_internal_contacts(db, row),
            "source_message_ids": _json_list(row.source_message_ids),
            "missing_information": _json_list(row.missing_information),
            "internal_reply_ids": _json_list(row.internal_reply_ids),
            "merge_count": row.merge_count,
            "first_reported_at": _display_time(row.first_reported_at),
            "last_activity_at": _display_time(row.last_activity_at),
            "context_summary": row.context_summary,
            "merge_reason": row.merge_reason,
            "decision_note": row.decision_note,
            "related_requirement_id": row.related_requirement_id,
            "created_at": _display_time(row.created_at),
            "source_messages": [_message_reference(item) for item in sorted(source_messages, key=lambda item: item.message_time)],
            "internal_replies": [_message_reference(item) for item in sorted(internal_replies, key=lambda item: item.message_time)],
            "jira": jira_link_for_requirement(db, row.id),
            "obsidian": obsidian_link_for_requirement(db, row.id),
            "status_update": _status_update_payload(db, row.id),
            "attachments": _requirement_attachment_links(db, row, "confirmed")
            if include_attachments else [],
            "attachment_candidates": _requirement_attachment_links(db, row, "candidate")
            if include_attachments else [],
        })
    return result


@app.get("/api/jira/status")
def jira_status():
    return JiraBridgeClient(get_settings()).status()


@app.get("/api/obsidian/status")
def obsidian_status(db: Session = Depends(get_db)):
    settings = get_settings()
    if not settings.obsidian_enabled:
        return {"enabled": False, "configured": False, "detail": "未启用 Obsidian 中转。"}
    links = list(db.scalars(select(RequirementObsidianLink).order_by(RequirementObsidianLink.status, RequirementObsidianLink.requirement_id)).all())
    counts: dict[str, int] = {}
    for link in links:
        counts[link.status] = counts.get(link.status, 0) + 1
    return {
        "enabled": True,
        "configured": bool(settings.obsidian_vault_dir),
        "vault_dir": settings.obsidian_vault_dir,
        "ticket_dir": settings.obsidian_ticket_dir,
        "auto_sync": settings.obsidian_auto_sync,
        "counts": counts,
        "running": obsidian_worker.is_alive(),
    }


@app.get("/api/ticket-statuses")
def ticket_statuses():
    return status_payload()


@app.get("/api/ticket-status-updates")
def ticket_status_updates(state: str = "all", limit: int = 200, db: Session = Depends(get_db)):
    query = select(RequirementStatusUpdate).order_by(RequirementStatusUpdate.message_time.desc(), RequirementStatusUpdate.id.desc()).limit(max(1, min(limit, 1000)))
    if state != "all":
        query = query.where(RequirementStatusUpdate.state == state)
    rows = list(db.scalars(query).all())
    return [
        {
            "id": row.id,
            "requirement_id": row.requirement_id,
            "source_message_id": row.source_message_id,
            "jira_key": row.jira_key,
            "status_key": row.status_key,
            "jira_status_name": row.jira_status_name,
            "status_label": row.status_label,
            "confidence": row.confidence,
            "evidence": row.evidence,
            "reason": row.reason,
            "state": row.state,
            "attempt_count": row.attempt_count,
            "last_error": row.last_error,
            "message_time": _display_time(row.message_time),
            "detected_at": _display_time(row.detected_at),
            "synced_at": _display_time(row.synced_at),
        }
        for row in rows
    ]


@app.post("/api/jira/full-sync")
def full_jira_sync(db: Session = Depends(get_db)):
    """One-click pipeline: create missing tickets, infer status, refresh all fields/comments."""
    settings = get_settings()
    if settings.obsidian_enabled:
        try:
            creation = sync_via_obsidian(db, settings)
        except (JiraBridgeError, ObsidianTicketError) as exc:
            raise HTTPException(503, str(exc)) from exc
    else:
        creation = {"enabled": False, "staged": 0, "ready": 0, "synced": 0, "failed": 0, "errors": []}

    status_backfill = infer_requirement_statuses_from_discussion(
        db,
        only_jira_linked=True,
        apply=True,
        batch_size=8,
    )
    status_process = process_pending_ticket_status_updates(db)

    refreshed = failed_refresh = 0
    refresh_errors: list[dict[str, str | int]] = []
    links = list(db.scalars(select(RequirementJiraLink)).all())
    for link in links:
        requirement = db.get(Requirement, link.requirement_id)
        if requirement is None or requirement.requirement_type in {"noise", "confirmation"} or requirement.status == "pending_review":
            continue
        try:
            # Existing tickets often have unchanged local text, but mappings,
            # consultants, contacts and comments can still have changed.
            link.payload_hash = ""
            link.status = "pending"
            db.commit()
            sync_requirement_to_jira(db, requirement, settings)
            refreshed += 1
        except JiraBridgeError as exc:
            failed_refresh += 1
            refresh_errors.append({"requirement_id": requirement.id, "jira_key": link.jira_key or "", "error": str(exc)})

    return {
        "creation": creation,
        "status_backfill": {
            "scanned": status_backfill.get("scanned", 0),
            "with_discussion": status_backfill.get("with_discussion", 0),
            "proposals": status_backfill.get("proposals", []),
            "results": status_backfill.get("results", []),
        },
        "status_process": status_process,
        "field_refresh": {
            "refreshed": refreshed,
            "failed": failed_refresh,
            "errors": refresh_errors,
        },
    }


@app.post("/api/ticket-status/backfill-discussion")
def backfill_ticket_status_discussion(
    apply: bool = Query(default=False),
    force: bool = Query(default=False),
    sync_now: bool = Query(default=False),
    limit: int | None = Query(default=None, ge=1, le=500),
    batch_size: int = Query(default=8, ge=1, le=16),
    db: Session = Depends(get_db),
):
    """Dry-run by default; apply=true enqueues the final inferred stage."""
    result = infer_requirement_statuses_from_discussion(
        db,
        only_jira_linked=True,
        apply=apply,
        force=force,
        batch_size=batch_size,
        limit=limit,
    )
    if apply and sync_now:
        result["jira_sync"] = process_pending_ticket_status_updates(db)
    return result


@app.get("/api/ticket-status/backfill-discussion")
def preview_ticket_status_discussion(
    force: bool = Query(default=False),
    limit: int | None = Query(default=None, ge=1, le=500),
    batch_size: int = Query(default=8, ge=1, le=16),
    db: Session = Depends(get_db),
):
    return infer_requirement_statuses_from_discussion(
        db,
        only_jira_linked=True,
        apply=False,
        force=force,
        batch_size=batch_size,
        limit=limit,
    )


@app.post("/api/ticket-status-updates/process")
def process_ticket_status_updates(db: Session = Depends(get_db)):
    return process_pending_ticket_status_updates(db)


@app.post("/api/obsidian/export")
def export_requirements_to_obsidian(db: Session = Depends(get_db)):
    try:
        return stage_unstaged_requirements(db)
    except ObsidianTicketError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post("/api/obsidian/process")
def process_obsidian_notes(db: Session = Depends(get_db)):
    try:
        return process_ready_obsidian_notes(db)
    except (JiraBridgeError, ObsidianTicketError) as exc:
        raise HTTPException(502, str(exc)) from exc


@app.post("/api/requirements/{requirement_id}/jira")
def sync_one_requirement_to_jira(requirement_id: int, db: Session = Depends(get_db)):
    requirement = db.get(Requirement, requirement_id)
    if requirement is None:
        raise HTTPException(404, "需求不存在")
    try:
        if get_settings().obsidian_enabled:
            return stage_requirement_for_obsidian(db, requirement)
    except (JiraBridgeError, ObsidianTicketError) as exc:
        raise HTTPException(502, str(exc)) from exc
    if requirement.requirement_type in {"noise", "confirmation", "user_error"} or requirement.status == "pending_review":
        raise HTTPException(409, "确认语、噪音或待人工确认项不会同步到 JIRA")
    try:
        return sync_requirement_to_jira(db, requirement)
    except (JiraBridgeError, ObsidianTicketError) as exc:
        raise HTTPException(502, str(exc)) from exc


@app.post("/api/requirements/backfill-missed")
async def backfill_missed_requirements(db: Session = Depends(get_db)):
    """定向补漏：重新评估被旧门禁拦下的客户消息，不破坏现有 Jira 关联。"""
    return await backfill_missed_messages(db)


@app.get("/api/route/stats")
def route_decision_stats(db: Session = Depends(get_db)):
    """路由决策统计：判定量、角色分布、置信分布、实体否决对（新规则素材）。"""
    import collections
    logs = list(db.scalars(select(RouteDecisionLog).order_by(RouteDecisionLog.id)).all())
    by_action = collections.Counter(log.action for log in logs)
    by_role = collections.Counter(log.role for log in logs)
    bands = collections.Counter(
        "high(>=0.75)" if log.confidence >= 0.75
        else "mid(0.4-0.75)" if log.confidence >= 0.4 else "low(<0.4)"
        for log in logs)
    veto_pairs = collections.Counter(
        log.entity_veto for log in logs if log.entity_veto)
    return {
        "total": len(logs),
        "by_action": dict(by_action),
        "by_role": dict(by_role),
        "by_confidence_band": dict(bands),
        "entity_veto_pairs": [
            {"pair": pair, "count": count}
            for pair, count in veto_pairs.most_common(10)
        ],
        "recent": [{
            "id": log.id, "target": log.target, "role": log.role,
            "confidence": log.confidence, "action": log.action,
            "message": log.message_excerpt[:60], "created_at": log.created_at.isoformat(),
        } for log in logs[-10:]],
    }


@app.post("/api/requirements/{requirement_id}/unlink")
def unlink_related_requirement(requirement_id: int, db: Session = Depends(get_db)):
    """人工解除与疑似原单的关联：转为独立需求。"""
    requirement = db.get(Requirement, requirement_id)
    if requirement is None:
        raise HTTPException(404, "需求不存在")
    old_target = requirement.related_requirement_id
    if not old_target:
        raise HTTPException(409, "该需求没有关联，无需解除")
    requirement.related_requirement_id = None
    if requirement.status == "pending_review":
        requirement.status = "confirmed"
    requirement.decision_note = (
        (requirement.decision_note + " | " if requirement.decision_note else "")
        + f"人工解除关联（原内部ID {old_target}），转为独立需求")[:500]
    import re as _re
    requirement.problem_description = _re.sub(
        r"（待确认：[^）]*）", "", requirement.problem_description or "")
    db.commit()
    return {"ok": True, "requirement_id": requirement_id,
            "removed_target": old_target}


@app.post("/api/requirements/{requirement_id}/restore")
def restore_requirement_from_user_error(requirement_id: int, db: Session = Depends(get_db)):
    """撤销操作问题标记：恢复为需求候选（可重新参与建单）。"""
    requirement = db.get(Requirement, requirement_id)
    if requirement is None:
        raise HTTPException(404, "需求不存在")
    if requirement.requirement_type != "user_error":
        raise HTTPException(409, "该需求不是操作问题，无需恢复")
    requirement.requirement_type = "requirement_candidate"
    requirement.decision_note = (
        (requirement.decision_note + " | " if requirement.decision_note else "")
        + "人工撤销操作问题标记，恢复为需求候选")[:500]
    db.commit()
    return {"ok": True, "requirement_id": requirement_id,
            "requirement_type": requirement.requirement_type}


@app.post("/api/requirements/{requirement_id}/confirm-pending")
def confirm_pending_requirement_endpoint(requirement_id: int, payload: dict, db: Session = Depends(get_db)):
    """人工处置待确认需求：归并到疑似原单，或确认为独立需求。"""
    requirement = db.get(Requirement, requirement_id)
    if requirement is None:
        raise HTTPException(404, "需求不存在")
    decision = (payload or {}).get("decision")
    if decision not in {"merge", "standalone"}:
        raise HTTPException(400, "decision 必须是 merge 或 standalone")
    from .services import confirm_pending_requirement
    return confirm_pending_requirement(db, requirement, decision)


@app.get("/api/manual-import/file")
def manual_import_file(name: str):
    settings = get_settings()
    manual_dir = Path(settings.manual_attachment_dir).resolve()
    manual_dir.mkdir(parents=True, exist_ok=True)
    path = (manual_dir / Path(name).name).resolve()
    if manual_dir not in path.parents or not path.is_file():
        raise HTTPException(404, "文件不存在")
    import mimetypes
    return FileResponse(path, filename=path.name, media_type=mimetypes.guess_type(path.name)[0])


@app.get("/api/manual-import/matches")
def manual_import_matches(db: Session = Depends(get_db)):
    """List manual saved files and pending attachment cards for human matching."""
    settings = get_settings()
    manual_dir = Path(settings.manual_attachment_dir)
    manual_dir.mkdir(parents=True, exist_ok=True)
    alias_path = manual_dir / "aliases.json"
    try:
        aliases = json.loads(alias_path.read_text(encoding="utf-8")) if alias_path.is_file() else {}
        if not isinstance(aliases, dict):
            aliases = {}
    except Exception:
        aliases = {}
    # 2026-11：并入内容指纹自动跟随（重复另存的文件视为已绑定，不再出现在待匹配列表）
    from .attachment_sync import _load_manual_aliases
    aliases = {**aliases, **_load_manual_aliases(manual_dir)}

    files = _manual_import_file_entries(manual_dir, aliases)

    rows = db.execute(
        select(WechatAttachment, WechatMessage, Group)
        .join(WechatMessage, WechatMessage.id == WechatAttachment.message_id)
        .join(Group, Group.id == WechatMessage.group_id)
        .where(WechatAttachment.processing_status == "pending", Group.enabled.is_(True))
        .order_by(WechatMessage.message_time, WechatAttachment.id)
    ).all()
    pending = []
    for attachment, message, group in rows:
        pending.append({
            "attachment_id": attachment.id,
            "file_name": attachment.file_name,
            "attachment_type": attachment.attachment_type,
            "group_name": group.group_name,
            "sender_name": message.sender_name,
            "message_time": _display_time(message.message_time),
            "content": message.content,
        })
    return {"manual_dir": str(manual_dir), "aliases": aliases, "files": files, "pending": pending}


@app.post("/api/manual-import/aliases")
def create_manual_import_aliases(payload: dict, db: Session = Depends(get_db)):
    mappings = payload.get("mappings")
    if not isinstance(mappings, list):
        raise HTTPException(400, "mappings 必须是数组")

    settings = get_settings()
    manual_dir = Path(settings.manual_attachment_dir)
    manual_dir.mkdir(parents=True, exist_ok=True)
    alias_path = manual_dir / "aliases.json"
    try:
        aliases = json.loads(alias_path.read_text(encoding="utf-8")) if alias_path.is_file() else {}
        if not isinstance(aliases, dict):
            aliases = {}
    except Exception:
        aliases = {}

    for item in mappings:
        if not isinstance(item, dict):
            raise HTTPException(400, "mapping 必须是对象")
        saved_file = str(item.get("saved_file") or "").strip()
        try:
            attachment_id = int(item.get("attachment_id"))
        except (TypeError, ValueError):
            raise HTTPException(400, "attachment_id 必须是整数")
        if not saved_file or Path(saved_file).name != saved_file:
            raise HTTPException(400, "saved_file 非法")
        if db.get(WechatAttachment, attachment_id) is None:
            raise HTTPException(404, f"附件不存在：{attachment_id}")
        aliases[saved_file] = attachment_id

    alias_path.write_text(json.dumps(aliases, ensure_ascii=False, indent=2), encoding="utf-8")
    from .attachment_sync import sync_wechat_attachment_files
    result = sync_wechat_attachment_files(db)
    return {"ok": True, "aliases": aliases, "sync": result}


_SEQUENCE_SAVE_NAME = re.compile(r"^微信图片_(\d{4})-(\d{2})-(\d{2})_(\d{2})(\d{2})(\d{2})_\d+")


def _manual_save_epoch(file_name: str, mtime: float) -> float:
    """Best-effort ordering key for WeChat saved files.

    WeChat 4.x renames saved pictures to 微信图片_保存时间_毫秒, so the
    embedded timestamp reflects save order. Other naming styles (for example
    微信图片_20261012153559_332_8.png) are not save-time names and fall back
    to the filesystem mtime.
    """
    match = _SEQUENCE_SAVE_NAME.match(file_name)
    if match is None:
        return mtime
    try:
        return datetime(*(int(part) for part in match.groups())).timestamp()
    except ValueError:
        return mtime


def _manual_import_file_entries(manual_dir: Path, aliases: dict) -> list[dict]:
    # ocr_cache.json 是智能建议（读图内容）的本地缓存，属于采集器内部文件，
    # 不是待匹配附件，永不出现在人工匹配列表。
    files = []
    for path in manual_dir.rglob("*"):
        if (not path.is_file() or path.name in {"aliases.json", "ocr_cache.json"}
                or path.name in aliases):
            continue
        stat = path.stat()
        files.append({
            "file_name": path.name,
            "size": stat.st_size,
            "modified_at": _display_time(datetime.fromtimestamp(stat.st_mtime, timezone.utc)),
            "save_ts": _manual_save_epoch(path.name, stat.st_mtime),
        })
    files.sort(key=lambda item: item["save_ts"])
    return files


def _match_score(ocr_text: str, ocr_dates: list[str], card_texts: list[str], card_time: str) -> tuple[float, list[str]]:
    """Score how well OCR content matches one attachment card's context."""
    score = 0.0
    hits: list[str] = []
    lowered = ocr_text.lower()
    seen: set[str] = set()
    for text in card_texts:
        for m in _TOKEN_RE.finditer(text or ""):
            token = m.group().lower().strip("._-")
            if len(token) >= 3 and token not in seen and token in lowered:
                seen.add(token)
                score += min(len(token), 12)
                hits.append(token)
    if ocr_dates and card_time:
        try:
            msg_date = datetime.strptime(card_time[:10], "%Y-%m-%d").date()
        except ValueError:
            msg_date = None
        if msg_date is not None:
            best = 0.0
            for ds in ocr_dates:
                try:
                    d = datetime.strptime(ds, "%Y-%m-%d").date()
                except ValueError:
                    continue
                delta = (msg_date - d).days
                if delta == 0 or abs(delta) <= 1:
                    best = max(best, 4.0)
                elif 0 < delta <= 7:
                    best = max(best, 3.0)
                elif 0 < delta <= 14:
                    best = max(best, 1.5)
            score += best
    return score, hits[:6]


@app.get("/api/manual-import/ocr-suggestions")
def manual_import_ocr_suggestions(since: str = "2026-10-12", db: Session = Depends(get_db)):
    """Suggest file->attachment pairs by OCR content vs requirement text and time."""
    settings = get_settings()
    manual_dir = Path(settings.manual_attachment_dir)
    manual_dir.mkdir(parents=True, exist_ok=True)
    alias_path = manual_dir / "aliases.json"
    try:
        aliases = json.loads(alias_path.read_text(encoding="utf-8")) if alias_path.is_file() else {}
        if not isinstance(aliases, dict):
            aliases = {}
    except Exception:
        aliases = {}
    # 2026-11：同样并入内容指纹自动跟随（见 manual_import_matches）
    from .attachment_sync import _load_manual_aliases
    aliases = {**aliases, **_load_manual_aliases(manual_dir)}
    files = [f for f in _manual_import_file_entries(manual_dir, aliases) if _SEQUENCE_SAVE_NAME.match(f["file_name"])]

    rows = db.execute(
        select(WechatAttachment, WechatMessage)
        .join(WechatMessage, WechatMessage.id == WechatAttachment.message_id)
        .join(Group, Group.id == WechatMessage.group_id)
        .where(
            WechatAttachment.processing_status == "pending",
            WechatAttachment.attachment_type != "video",
            Group.enabled.is_(True),
        )
        .order_by(WechatMessage.message_time, WechatAttachment.id)
    ).all()
    cards = []
    for attachment, message in rows:
        msg_dt = _display_time(message.message_time)
        msg_time = msg_dt.strftime("%Y-%m-%dT%H:%M:%S") if msg_dt else ""
        if since and msg_time < since:
            continue
        desc_rows = db.execute(
            select(Requirement.problem_description)
            .join(RequirementAttachmentLink, RequirementAttachmentLink.requirement_id == Requirement.id)
            .where(RequirementAttachmentLink.attachment_id == attachment.id)
        ).all()
        texts = [attachment.file_name or "", message.content or ""]
        texts.extend(str(r[0]) for r in desc_rows)
        cards.append({"id": attachment.id, "time": msg_time, "texts": texts})

    suggestions: dict[str, dict[str, Any]] = {}
    for f in files:
        path = manual_dir / f["file_name"]
        try:
            text, dates = _ocr_image(path)
        except Exception:
            continue
        if not text:
            continue
        scored = []
        for card in cards:
            score, hits = _match_score(text, dates, card["texts"], card["time"])
            scored.append((score, card["id"], hits))
        scored.sort(key=lambda item: item[0], reverse=True)
        if scored and scored[0][0] >= 3:
            best = scored[0]
            second = scored[1] if len(scored) > 1 else (0.0, None, [])
            if best[0] - second[0] >= 2:
                suggestions[f["file_name"]] = {
                    "card_id": best[1],
                    "score": round(best[0], 1),
                    "hits": best[2],
                    "dates": dates,
                }
    return {"suggestions": suggestions, "files": len(files), "cards": len(cards)}








@app.post("/api/wxkey/refresh")
def wxkey_refresh() -> dict[str, Any]:
    """Manually trigger decrypted database refresh (maintenance)."""
    ok = wechat_connector._refresh_decrypted_databases()
    status = wechat_connector.status()
    return {"ok": ok, "refresh_error": status.get("last_refresh_error", ""), "connected": status.get("connected")}
@app.get("/api/wxkey/db-status")
def wxkey_db_status() -> dict[str, Any]:
    """Debug: encrypted source vs decrypted snapshot mtimes (WAL staleness check)."""
    import os as _os
    base = Path.home() / "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files"
    candidates = []
    if base.is_dir():
        for root, dirs, files in _os.walk(base):
            if "db_storage" in dirs:
                p = Path(root) / "db_storage"
                marker = p / "message"
                mtime = marker.stat().st_mtime if marker.exists() else p.stat().st_mtime
                candidates.append((mtime, p))
            if root[len(str(base)):].count(_os.sep) >= 3:
                dirs.clear()
    src_dir = max(candidates, key=lambda x: x[0])[1] if candidates else None
    dec_root = Path(get_settings().wxkey_decrypted_dir).resolve() if hasattr(get_settings(), "wxkey_decrypted_dir") else Path(__file__).resolve().parents[1] / "storage/wxkey/decrypted"
    out: dict[str, Any] = {"source_dir": str(src_dir) if src_dir else None, "files": []}
    if src_dir is None:
        return out
    for src in sorted((src_dir / "message").glob("message*.db")):
        entry: dict[str, Any] = {"name": src.name, "src_mtime": src.stat().st_mtime, "src_size": src.stat().st_size}
        for suffix in ("-wal", "-shm"):
            p = Path(str(src) + suffix)
            if p.is_file():
                entry[suffix[1:]] = {"mtime": p.stat().st_mtime, "size": p.stat().st_size}
        dst = dec_root / "message" / src.name
        if dst.is_file():
            entry["dec_mtime"] = dst.stat().st_mtime
            entry["dec_size"] = dst.stat().st_size
        out["files"].append(entry)
    out["now"] = datetime.now(timezone.utc).timestamp()

    import sqlite3 as _sq
    dec_root = Path(__file__).resolve().parents[1] / "storage/wxkey/decrypted"
    for src in [dec_root / "message" / "message_0.db"]:
        try:
            conn = _sq.connect(f"file:{src}?mode=ro", uri=True)
            out["integrity"] = conn.execute("PRAGMA quick_check").fetchall()[:3]
            tables = conn.execute("select name from sqlite_master where type='table' order by name limit 5").fetchall()
            out["tables_sample"] = [t[0] for t in tables]
            conn.close()
        except Exception as exc:
            out["integrity"] = f"ERROR: {exc}"
    return out
@app.get("/api/manual-import/ocr-debug")
def manual_import_ocr_debug(since: str = "2026-10-12", db: Session = Depends(get_db)):
    """Return top scored candidates per saved image for operator-side matching."""
    settings = get_settings()
    manual_dir = Path(settings.manual_attachment_dir)
    manual_dir.mkdir(parents=True, exist_ok=True)
    alias_path = manual_dir / "aliases.json"
    try:
        aliases = json.loads(alias_path.read_text(encoding="utf-8")) if alias_path.is_file() else {}
        if not isinstance(aliases, dict):
            aliases = {}
    except Exception:
        aliases = {}
    image_exts = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}
    files = [f for f in _manual_import_file_entries(manual_dir, aliases)
             if Path(f["file_name"]).suffix.lower() in image_exts]

    rows = db.execute(
        select(WechatAttachment, WechatMessage)
        .join(WechatMessage, WechatMessage.id == WechatAttachment.message_id)
        .join(Group, Group.id == WechatMessage.group_id)
        .where(
            WechatAttachment.processing_status == "pending",
            WechatAttachment.attachment_type != "video",
            Group.enabled.is_(True),
        )
        .order_by(WechatMessage.message_time, WechatAttachment.id)
    ).all()
    cards = []
    for attachment, message in rows:
        msg_dt = _display_time(message.message_time)
        msg_time = msg_dt.strftime("%Y-%m-%dT%H:%M:%S") if msg_dt else ""
        if since and msg_time < since:
            continue
        desc_rows = db.execute(
            select(Requirement.problem_description)
            .join(RequirementAttachmentLink, RequirementAttachmentLink.requirement_id == Requirement.id)
            .where(RequirementAttachmentLink.attachment_id == attachment.id)
        ).all()
        texts = [attachment.file_name or "", message.content or ""]
        texts.extend(str(r[0]) for r in desc_rows)
        cards.append({"id": attachment.id, "time": msg_time, "texts": texts})

    out: dict[str, Any] = {}
    for f in files:
        path = manual_dir / f["file_name"]
        try:
            text, dates = _ocr_image(path)
        except Exception:
            continue
        scored = []
        for card in cards:
            score, hits = _match_score(text, dates, card["texts"], card["time"])
            scored.append({
                "card_id": card["id"], "time": card["time"], "score": round(score, 1),
                "hits": hits, "texts": card["texts"][:4],
            })
        scored.sort(key=lambda item: item["score"], reverse=True)
        out[f["file_name"]] = {
            "save_ts": f.get("save_ts"), "ocr": (text or "")[:400], "dates": dates, "top": scored[:5],
        }
    return {"files": out, "cards": len(cards)}
@app.get("/manual-import", response_class=HTMLResponse)
def manual_import_page():
    page = r"""<!doctype html><html><head><meta charset="utf-8"><title>附件人工匹配</title>
<style>
body{font-family:Arial;margin:20px}
.toolbar{position:sticky;top:0;background:#fff;padding:12px;border-bottom:1px solid #ddd;z-index:9;display:flex;gap:12px;align-items:center;flex-wrap:wrap}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(380px,1fr));gap:16px}
.card{border:1px solid #ddd;padding:12px;border-radius:8px}
img{max-width:100%;max-height:260px;display:block;margin-bottom:8px}
select{width:100%;padding:6px}
button{background:#1677ff;color:#fff;border:0;padding:8px 12px;border-radius:6px;cursor:pointer}
button.small{background:#eee;color:#333;font-size:12px;padding:4px 8px;margin-top:4px}
button.ghost{background:#fafafa;color:#999;border:1px solid #e5e5e5}
.muted{color:#666;font-size:12px}
.seqbox{margin-bottom:24px}
.seqbox h3{margin-top:0}
table.seq{width:100%;border-collapse:collapse}
table.seq td,table.seq th{border-bottom:1px solid #eee;padding:8px;vertical-align:top;text-align:left}
table.seq td img{max-width:240px;max-height:160px}
.rowact{display:flex;gap:6px}
tr.held>td{background:#fffbe6}
td.pick{cursor:pointer}
select.manual{background:#fffbe6}
</style></head><body>
<div class="toolbar"><b>附件人工匹配</b>
<input type="file" id="upfile" style="display:none" onchange="uploadManualFile(this)">
<button class="small" style="background:#0e9f6e" onclick="document.getElementById('upfile').click()">⬆ 上传文件</button>
<label>开始日期 <input id="since" type="date" value="2026-10-12"></label>
<label>配对方向 <select id="seqdir"><option value="asc">消息时间正序（先保存最早的）</option><option value="desc">消息时间倒序（先保存最新的）</option></select></label>
<label>搜索 <input id="search" placeholder="文件名/发送人/内容"></label>
<button onclick="saveAll()">保存全部映射并同步</button>
<span id="status"></span></div>
<div id="content">加载中…</div>
<script>
let DATA={files:[],pending:[],aliases:{}};
let skipFiles=new Set(JSON.parse(localStorage.getItem('mi_skipFiles')||'[]'));
let skipCards=new Set(JSON.parse(localStorage.getItem('mi_skipCards')||'[]'));
let overrides=JSON.parse(localStorage.getItem('mi_overrides')||'{}');
function persistSeq(){localStorage.setItem('mi_skipFiles',JSON.stringify([...skipFiles]));localStorage.setItem('mi_skipCards',JSON.stringify([...skipCards]));localStorage.setItem('mi_overrides',JSON.stringify(overrides))}
let hand=null;
let sugg=null,suggLoading=false;
async function api(u,o){const r=await fetch(u,o);const d=await r.json();if(!r.ok)throw new Error(d.detail||JSON.stringify(d));return d}
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function unmatchedFiles(){return DATA.files.filter(f=>!DATA.aliases[f.file_name])}
function isSequenceFile(f){return /^微信图片_\d{4}-\d{2}-\d{2}_\d{6}_\d+\./.test(f.file_name)}
function allPending(){const since=document.getElementById('since').value;return DATA.pending
 .filter(p=>p.attachment_type!=='video'&&(!since||p.message_time>=since))
 .sort((a,b)=>a.message_time<b.message_time?-1:a.message_time>b.message_time?1:a.attachment_id-b.attachment_id)}
function filesPool(){return unmatchedFiles().filter(isSequenceFile).sort((a,b)=>a.save_ts-b.save_ts).filter(f=>!skipFiles.has(f.file_name))}
function cardsPool(){const dir=document.getElementById('seqdir').value;let c=allPending();if(dir==='desc')c=[...c].reverse();return c.filter(p=>!skipCards.has(p.attachment_id))}
function render(){
 const q=document.getElementById('search').value.toLowerCase();
 const files=filesPool(), cards=cardsPool();
 const n=Math.min(files.length,cards.length);
 let sh=`<div class="card seqbox"><h3>顺序批量配对 <button class="small" onclick="loadSugg()">智能建议（读图内容）</button> <button class="small" onclick="acceptAllSugg()">一键采纳全部建议</button> <button class="small" onclick="resetSkips()">重置全部调整</button>${suggLoading?'<span class="muted">正在识别图片内容…首次约需一分钟</span>':''}</h3>`;
 sh+=`<div class="muted">错位通常是因为中间混入了"多余的图"（系统里没有对应附件，比如原生聊天图片）或"多余的附件"（你没有另存的）。对应行点一下按钮跳过它，<b>后面的行会自动重新对齐</b>。个别行仍不对就直接改下拉框。</div>`;
 if(skipFiles.size||skipCards.size)sh+=`<div class="muted">已跳过：${skipFiles.size} 张图、${skipCards.size} 个附件</div>`;
 sh+=`<table class="seq"><tr><th>用</th><th>#</th><th>你另存的文件（按保存时间）</th><th>系统待补附件（按消息时间${document.getElementById('seqdir').value==='desc'?'倒序':'正序'}）</th></tr>`;
 for(let i=0;i<n;i++){const f=files[i],c=cards[i];
  const chosen=overrides[f.file_name]??c.attachment_id;
  const held=hand===f.file_name;
  const manual=overrides[f.file_name]!==undefined&&overrides[f.file_name]!==c.attachment_id;
  sh+=`<tr${held?' class="held"':''}><td><input type="checkbox" class="use" checked></td><td>${i+1}</td>`;
  sh+=`<td class="pick" onclick="pickHand('${esc(f.file_name)}')"><img src="/api/manual-import/file?name=${encodeURIComponent(f.file_name)}"><b>${esc(f.file_name)}</b><div class="muted">${f.size} bytes${held?' · 已选中：点右侧“配对到此行”':''}</div><div class="rowact"><button class="small ghost" onclick="skipFileAt(${i})">此图多余</button></div></td>`;
  sh+=`<td><b>#${c.attachment_id} ${esc(c.file_name)}</b><div class="muted">${c.message_time} · ${esc(c.sender_name)} · ${esc(c.group_name)}</div><select class="${manual?'manual':''}" data-saved="${esc(f.file_name)}" onchange="setOverride(this)">`;
  allPending().forEach(p=>{sh+=`<option value="${p.attachment_id}"${p.attachment_id===chosen?' selected':''}>#${p.attachment_id} · ${esc(p.file_name)} · ${p.message_time} · ${esc(p.sender_name)}</option>`});
  sh+=`</select>`;
  const sg=sugg?sugg[f.file_name]:null;
  if(sg){
    if(sg.card_id===chosen){sh+=`<div class="muted" style="color:green">✓ OCR内容一致</div>`}
    else{sh+=`<div class="muted" style="color:#d48806">OCR建议 #${sg.card_id}（命中：${esc((sg.hits||[]).join('、'))}） <button class="small" onclick="acceptSugg('${esc(f.file_name)}')">采纳</button></div>`}
  }
  sh+=`<div class="rowact"><button class="small ghost" onclick="skipCardAt(${i})">此附件多余</button><button class="small" onclick="bindHand(${i})">${hand?'把选中的图配到这一行':'配对到此行'}</button></div></td></tr>`;
 }
 sh+=`</table>`;
 const extraFiles=files.slice(n), extraCards=cards.slice(n);
 if(extraFiles.length){sh+=`<div class="muted">剩 ${extraFiles.length} 张图没有可配对的附件（多半是原生图片或未入库附件）：${extraFiles.slice(0,5).map(f=>esc(f.file_name)).join('、')}${extraFiles.length>5?'…':''}</div>`;}
 if(extraCards.length){sh+=`<div class="muted">剩 ${extraCards.length} 个附件没有对应的另存图。</div>`;}
 if(!n)sh+=`<div class="muted">当前没有可顺序配对的文件。</div>`;
 sh+=`</div>`;
 const allSeq=new Set(unmatchedFiles().filter(isSequenceFile).map(f=>f.file_name));
 const rest=unmatchedFiles().filter(f=>!allSeq.has(f.file_name)||skipFiles.has(f.file_name)).filter(f=>!q||f.file_name.toLowerCase().includes(q));
 let h=sh+`<h3>其余未匹配文件（手动选择）</h3><div class="grid">`;
 rest.forEach(f=>{h+=`<div class="card"><img src="/api/manual-import/file?name=${encodeURIComponent(f.file_name)}"><b>${esc(f.file_name)}</b><div class="muted">${f.size} bytes · ${f.modified_at}</div><select data-saved="${esc(f.file_name)}"><option value="">选择附件 ID…</option>`;
  allPending().forEach(p=>{h+=`<option value="${p.attachment_id}">#${p.attachment_id} · ${esc(p.file_name)} · ${p.message_time} · ${esc(p.sender_name)}</option>`});
  h+=`</select></div>`});
 h+=`</div>`;
 if(!rest.length)h+=`<p>没有其余未匹配文件。</p>`;
 document.getElementById('content').innerHTML=h;
}
document.getElementById('since').oninput=render;
document.getElementById('search').oninput=render;
document.getElementById('seqdir').onchange=render;
async function loadSugg(){suggLoading=true;render();try{const d=await api('/api/manual-import/ocr-suggestions?since='+encodeURIComponent(document.getElementById('since').value));sugg=d.suggestions}catch(e){alert(e.message)}suggLoading=false;render()}
function acceptSugg(f){if(sugg&&sugg[f]){overrides[f]=sugg[f].card_id;render()}}
function acceptAllSugg(){if(!sugg){alert('请先点“智能建议（读图内容）”');return}for(const f in sugg){overrides[f]=sugg[f].card_id}render()}
function pickHand(n){hand=(hand===n?null:n);render()}
function bindHand(i){if(!hand){alert('请先点一下左边的某张图，再点这行按钮');return}const c=cardsPool()[i];if(!c){alert('这一行没有附件');return}overrides[hand]=c.attachment_id;hand=null;render()}
function skipFileAt(i){const f=filesPool()[i];if(f)skipFiles.add(f.file_name);persistSeq();render()}
function skipCardAt(i){const c=cardsPool()[i];if(c)skipCards.add(c.attachment_id);persistSeq();render()}
function resetSkips(){skipFiles.clear();skipCards.clear();overrides={};localStorage.removeItem('mi_skipFiles');localStorage.removeItem('mi_skipCards');localStorage.removeItem('mi_overrides');render()}
function setOverride(sel){const f=sel.dataset.saved;if(!f)return;if(sel.value)overrides[f]=parseInt(sel.value);else delete overrides[f];persistSeq()}
async function uploadManualFile(input){
  const f=input.files[0];if(!f)return;
  const fd=new FormData();fd.append('file',f);
  try{const r=await api('/api/manual-import/upload',{method:'POST',body:fd});
    alert(`已上传：${r.file_name}（${Math.round(r.size/1024)}KB）\n请在下方卡片下拉框选择对应附件 ID，然后点“保存全部映射并同步”`);
    await loadData();
  }catch(e){alert('上传失败：'+e.message)}
  input.value='';
}
async function saveAll(){
 const maps=[...document.querySelectorAll('select[data-saved]')]
  .filter(x=>{const row=x.closest('tr');return !row||!(row.querySelector('input.use'))||row.querySelector('input.use').checked})
  .map(x=>({saved_file:x.dataset.saved,attachment_id:x.value})).filter(x=>x.attachment_id);
 const seen=new Set(),dup=new Set();
 maps.forEach(m=>{if(seen.has(m.attachment_id))dup.add(m.attachment_id);seen.add(m.attachment_id)});
 if(dup.size){alert('同一个附件 ID 被选了多次，请先修正重复行：'+[...dup].join(', '));return}
 if(!maps.length){alert('请先选择映射');return}
 try{const r=await api('/api/manual-import/aliases',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mappings:maps})});
  document.getElementById('status').textContent=`已保存 ${maps.length} 条并同步：导入 ${r.sync.imported||0}`;
  skipFiles.clear();skipCards.clear();overrides={};
  localStorage.removeItem('mi_skipFiles');localStorage.removeItem('mi_skipCards');localStorage.removeItem('mi_overrides');
  await loadData();}catch(e){document.getElementById('status').textContent=e.message}
}
async function loadData(){DATA=await api('/api/manual-import/matches');render()}
loadData()
</script></body></html>"""
    return HTMLResponse(page)


# ===== SQLite 浏览器（只读，供检查附件/需求落库结构） =====
import re as _re_sqlite
import sqlite3 as _sqlite3


def _sqlite_db_path() -> Path:
    database = str(engine.url.database or get_settings().database_url)
    path = Path(database).expanduser()
    if not path.is_absolute():
        path = Path(__file__).resolve().parent.parent / path
    return path.resolve()


def _sqlite_connect() -> _sqlite3.Connection:
    path = _sqlite_db_path()
    conn = _sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = _sqlite3.Row
    return conn


def _sqlite_table_names(conn: _sqlite3.Connection) -> list[str]:
    return [
        row[0] for row in conn.execute(
            "select name from sqlite_master "
            "where type='table' and name not like 'sqlite_%' order by name"
        )
    ]


def _sqlite_cell(value):
    if isinstance(value, bytes):
        return f"<{len(value)} bytes>"
    return value


@app.get("/api/sqlite/tables")
def sqlite_tables():
    with _sqlite_connect() as conn:
        names = _sqlite_table_names(conn)
        tables = []
        for name in names:
            columns = [
                {"name": row[1], "type": row[2], "notnull": bool(row[3]), "pk": bool(row[5])}
                for row in conn.execute(f"PRAGMA table_info('{name}')")
            ]
            count = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
            tables.append({"name": name, "rows": count, "columns": columns})
        return {
            "database": str(_sqlite_db_path()),
            "tables": tables,
            "total_tables": len(tables),
            "total_rows": sum(item["rows"] for item in tables),
        }


@app.get("/api/sqlite/table/{table_name}")
def sqlite_table(table_name: str, limit: int = 100, offset: int = 0):
    if not _re_sqlite.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table_name):
        raise HTTPException(400, "表名非法")
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    with _sqlite_connect() as conn:
        exists = conn.execute(
            "select 1 from sqlite_master where type='table' and name=?", (table_name,)
        ).fetchone()
        if not exists:
            raise HTTPException(404, "表不存在")
        columns = [row[1] for row in conn.execute(f"PRAGMA table_info('{table_name}')")]
        rows = conn.execute(
            f'SELECT * FROM "{table_name}" ORDER BY rowid DESC LIMIT ? OFFSET ?',
            (limit, offset),
        ).fetchall()
        count = conn.execute(f'SELECT COUNT(*) FROM "{table_name}"').fetchone()[0]
        return {
            "table": table_name,
            "columns": columns,
            "rows": [[_sqlite_cell(value) for value in row] for row in rows],
            "total": count,
            "limit": limit,
            "offset": offset,
        }


@app.get("/sqlite", response_class=HTMLResponse)
def sqlite_browser_page():
    page = r'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>SQLite 落库检查</title>
<style>
body{font-family:system-ui;margin:0;display:flex;height:100vh;background:#f6f8fa;color:#172b4d}
aside{width:330px;min-width:280px;overflow:auto;border-right:1px solid #ddd;background:#fff;padding:16px}
main{flex:1;overflow:auto;padding:16px}
h1{font-size:20px;margin:0 0 12px}
.tbtn{display:block;width:100%;text-align:left;border:1px solid #e3e6ea;background:#fff;border-radius:8px;padding:9px 10px;margin:6px 0;cursor:pointer}
.tbtn:hover{background:#f0f6ff}
.tbtn.active{border-color:#1677ff;background:#eef5ff}
.meta{font-size:12px;color:#667085}
table{border-collapse:collapse;width:100%;background:#fff;border:1px solid #ddd;border-radius:8px;overflow:hidden}
th,td{border-bottom:1px solid #e8eaee;padding:8px 10px;text-align:left;font-size:12px;vertical-align:top;max-width:340px;overflow-wrap:anywhere}
th{background:#f2f4f7;position:sticky;top:0}
tr:hover td{background:#fafcff}
.toolbar{display:flex;gap:8px;align-items:center;margin-bottom:12px;flex-wrap:wrap}
input,select{padding:8px;border:1px solid #ccc;border-radius:6px}
.badge{background:#eef5ff;color:#1677ff;border-radius:99px;padding:2px 8px;font-size:12px}
.schema{white-space:pre-wrap;background:#fff;border:1px solid #ddd;border-radius:8px;padding:10px;font-family:ui-monospace;font-size:12px}
</style></head><body>
<aside><h1>SQLite 落库检查</h1><div id="dbmeta" class="meta">加载中…</div><div id="tables"></div></aside>
<main><div class="toolbar"><input id="q" placeholder="过滤当前页数据"><select id="limit"><option>50</option><option selected>100</option><option>200</option><option>500</option></select><span id="rowmeta" class="meta"></span></div><div id="schema" class="schema"></div><div id="content"></div></main>
<script>
let tables=[],active=null,rows=[],columns=[];
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function api(path){const r=await fetch(path);if(!r.ok)throw new Error((await r.json().catch(()=>({}))).detail||r.statusText);return r.json()}
function renderTable(q=''){
 if(!rows.length){document.getElementById('content').innerHTML='<p class="meta">表为空</p>';return}
 const needle=q.trim().toLowerCase();
 const shown=needle?rows.filter(r=>r.some(v=>String(v??'').toLowerCase().includes(needle))):rows;
 const head=columns.map(c=>`<th>${esc(c)}</th>`).join('');
 const body=shown.slice(0,300).map(r=>'<tr>'+r.map(v=>`<td>${esc(v)}</td>`).join('')+'</tr>').join('');
 document.getElementById('content').innerHTML=`<table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;
 document.getElementById('rowmeta').textContent=`显示 ${shown.length} / ${rows.length} 行（当前页）`;
}
async function loadTable(t){
 active=t.name;
 document.querySelectorAll('.tbtn').forEach(b=>b.classList.toggle('active',b.dataset.name===t.name));
 document.getElementById('schema').textContent=t.columns.map(c=>`${c.name} ${c.type||''}${c.pk?' PK':''}${c.notnull?' NOT NULL':''}`).join('\n');
 const d=await api(`/api/sqlite/table/${encodeURIComponent(t.name)}?limit=${document.getElementById('limit').value}`);
 rows=d.rows;columns=d.columns;renderTable(document.getElementById('q').value);
}
async function load(){
 const d=await api('/api/sqlite/tables');tables=d.tables;
 document.getElementById('dbmeta').innerHTML=`${esc(d.database)}<br><span class="badge">${d.total_tables} 表</span> <span class="badge">${d.total_rows} 行</span>`;
 document.getElementById('tables').innerHTML=tables.map(t=>`<button class="tbtn" data-name="${esc(t.name)}"><b>${esc(t.name)}</b><div class="meta">${t.rows} 行 · ${t.columns.length} 列</div></button>`).join('');
 document.querySelectorAll('.tbtn').forEach((b,i)=>b.onclick=()=>loadTable(tables[i]).catch(e=>alert(e.message)));
}
document.getElementById('q').oninput=e=>renderTable(e.target.value);
document.getElementById('limit').onchange=()=>{if(active)loadTable(tables.find(t=>t.name===active))};
load().catch(e=>{document.getElementById('dbmeta').textContent=e.message});
</script></body></html>'''
    return HTMLResponse(page)


@app.post("/api/attachments/sync-wechat-files")
def sync_wechat_attachment_files_endpoint(db: Session = Depends(get_db)):
    """解析监控群文件卡片；时间窗目录兜底保持暂停，避免跨会话错配。"""
    from .attachment_sync import sync_wechat_attachment_files
    return sync_wechat_attachment_files(db)




@app.post("/api/requirements/{requirement_id}/feedback")
def submit_requirement_feedback(requirement_id: int, payload: dict, request: Request, db: Session = Depends(get_db)):
    """识别反馈：试用者/操作员对需求识别结果的纠错标注（门禁放行试用角色）。"""
    if db.get(Requirement, requirement_id) is None:
        raise HTTPException(404, "requirement not found")
    tag = str(payload.get("tag") or "").strip()
    if tag not in {"split", "merge", "owner", "attachment", "other"}:
        raise HTTPException(400, "tag 必须是 split/merge/owner/attachment/other 之一")
    from .models import RequirementFeedback
    role = getattr(request.state, "role", "operator")
    row = RequirementFeedback(
        requirement_id=requirement_id, tag=tag,
        note=str(payload.get("note") or "")[:2000],
        created_by=role,
    )
    db.add(row); db.commit()
    return {"ok": True, "feedback_id": row.id}


@app.get("/api/feedback/summary")
def feedback_summary(db: Session = Depends(get_db)):
    """待处理反馈汇总（操作员）。"""
    from .models import RequirementFeedback
    rows = db.execute(
        select(RequirementFeedback, Requirement.ticket_number)
        .join(Requirement, Requirement.id == RequirementFeedback.requirement_id)
        .order_by(RequirementFeedback.created_at.desc()).limit(100)
    ).all()
    return [
        {"feedback_id": fb.id, "requirement_id": fb.requirement_id,
         "ticket_number": num, "tag": fb.tag, "note": fb.note,
         "created_by": fb.created_by, "created_at": _display_time(fb.created_at)}
        for fb, num in rows
    ]


@app.get("/api/debug/db")
def debug_db():
    """数据库诊断：连接 URL + 各表行数（操作员）。"""
    from sqlalchemy import text as _t

    from app.db import engine
    with engine.connect() as conn:
        url = str(engine.url)
        reqs = conn.execute(_t("select count(*) from requirements")).scalar()
        msgs = conn.execute(_t("select count(*) from wechat_messages")).fetchone()[0] if True else 0
    return {"db_url": url, "requirements": reqs, "messages": msgs}


@app.get("/api/debug/runtime")
def debug_runtime():
    """运行时诊断：进程身份 + 关键配置实况（操作员）。"""
    import os as _os
    s = get_settings()
    return {
        "pid": _os.getpid(),
        "cwd": _os.getcwd(),
        "obsidian_jira_paused": s.obsidian_jira_paused,
        "jira_bridge_url": s.jira_bridge_url,
        "access_operator_code_set": bool(s.access_operator_code),
        "access_trial_code_set": bool(s.access_trial_code),
        "case_injection_enabled": s.case_injection_enabled,
        "wechat_local_cache_scan": s.wechat_local_cache_scan,
    }


@app.get("/api/wxkey/image-probe")
def wxkey_image_probe():
    """原生图片捕获探针：媒体目录/解密格式实证报告（操作员）。"""
    from .wxkey_media import probe
    return probe(max_images=6)


@app.post("/api/wxkey/capture-native-images")
def wxkey_capture_native_images(days: int = 60, db: Session = Depends(get_db)):
    """原生聊天图片自动捕获：解密→附件落库（同步流程亦会周期调用）。"""
    from .wxkey_media import capture_native_images
    return capture_native_images(db, days=days)


@app.post("/api/requirements/{requirement_id}/attachments/upload")
async def upload_requirement_attachment(
    requirement_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    """需求级文件接口：显式上传证据并自动匹配原生聊天图片元数据。"""
    requirement = db.get(Requirement, requirement_id)
    if requirement is None:
        raise HTTPException(404, "需求不存在")
    data = await file.read()
    if not data:
        raise HTTPException(400, "空文件")
    if len(data) > 200 * 1024 * 1024:
        raise HTTPException(400, "文件超过 200MB 上限")
    try:
        return store_requirement_file(
            db,
            requirement=requirement,
            original_name=file.filename,
            data=data,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/manual-import/upload")
async def upload_manual_file(file: UploadFile = File(...), db: Session = Depends(get_db)):
    """试用者/操作员从本机上传附件文件到人工匹配目录（顾问无法直写服务器文件夹）。"""
    settings = get_settings()
    manual_dir = Path(settings.manual_attachment_dir)
    manual_dir.mkdir(parents=True, exist_ok=True)
    raw_name = Path(file.filename or "").name
    if not raw_name or raw_name.startswith(".") or raw_name in {"aliases.json", "ocr_cache.json"}:
        raise HTTPException(400, "文件名非法")
    data = await file.read()
    if len(data) > 200 * 1024 * 1024:
        raise HTTPException(400, "文件超过 200MB 上限")
    if not data:
        raise HTTPException(400, "空文件")
    dest = manual_dir / raw_name
    i = 1
    stem, suffix = Path(raw_name).stem, Path(raw_name).suffix
    while dest.exists():
        dest = manual_dir / f"{stem}_{i}{suffix}"
        i += 1
    dest.write_bytes(data)
    return {"ok": True, "file_name": dest.name, "size": len(data)}


@app.post("/api/requirements/{requirement_id}/mark-evidence")
def mark_requirement_as_evidence(requirement_id: int, db: Session = Depends(get_db)):
    """人工标记：该条是向顾问提供的资料/回答（证据），并入最近的需求，不独立成单。"""
    from types import SimpleNamespace
    requirement = db.get(Requirement, requirement_id)
    if requirement is None:
        raise HTTPException(404, "需求不存在")
    group_id = db.scalar(
        select(MessageContext.group_id).where(MessageContext.id == requirement.context_id))
    target = db.scalars(
        select(Requirement)
        .join(MessageContext, MessageContext.id == Requirement.context_id)
        .where(MessageContext.group_id == group_id, Requirement.id != requirement_id,
               Requirement.status.notin_(["merged", "duplicate"]),
               Requirement.requirement_type.notin_(["noise", "confirmation", "user_error"]))
        .order_by(Requirement.requirement_date.desc()).limit(1)
    ).first()
    if target is None:
        raise HTTPException(409, "群内没有可并入的需求")
    ids = _json_list(target.source_message_ids) + _json_list(requirement.source_message_ids)
    target.source_message_ids = json.dumps(list(dict.fromkeys(ids)), ensure_ascii=False)
    target.merge_count = (target.merge_count or 0) + 1
    # 2026-11 修正：归并只允许把最近活动向前推（max）。
    # 旧实现直接覆盖，把群内最新需求的最近活动倒写回被并入旧单的
    # 10-26 时间，出现“首次提出晚于最近活动”的倒挂（需求单 #43 实证）。
    target.last_activity_at = max(
        target.last_activity_at or target.requirement_date,
        requirement.last_activity_at or requirement.requirement_date,
    )
    target.decision_note = (
        (target.decision_note + " | " if target.decision_note else "")
        + f"人工确认：需求单 #{requirement.ticket_number or requirement.id}"
          "为向顾问提供的资料/回答，并入本单")[:500]
    pseudo_message = SimpleNamespace(
        source_message_id=f"mark-evidence-{requirement_id}",
        content="人工标记：此为向顾问提供的资料/回答",
        sender_name="人工", sender_role="internal")
    _log_route_decision(db, db.get(Group, group_id), pseudo_message,
                        {"target": str(target.id), "role": "evidence",
                         "confidence": 1.0, "reason": "人工确认"},
                        "evidence_attached_manual", requirement_id=target.id)
    db.delete(requirement)
    db.commit()
    return {"ok": True, "merged_into": target.id, "ticket_number": target.ticket_number}


@app.post("/api/requirements/{requirement_id}/mark-user-error")
def mark_requirement_as_user_error(requirement_id: int, payload: dict | None = None, db: Session = Depends(get_db)):
    """标记为操作问题（非需求）：改类型、删已建 Jira 单、存案例。"""
    requirement = db.get(Requirement, requirement_id)
    if requirement is None:
        raise HTTPException(404, "需求不存在")
    evidence = ((payload or {}).get("evidence") or "").strip()
    from .services import mark_requirement_user_error
    return mark_requirement_user_error(db, requirement, evidence=evidence, source="manual")


@app.post("/api/requirements/jira/batch")
def batch_sync_requirements_to_jira(payload: dict, db: Session = Depends(get_db)):
    """勾选批量建 Ticket，服务端强制查重：同一问题只建一张 Jira 单。

    查重锚点 = 已有 Jira 单的需求（含本批次先同步成功的）。命中疑似重复
    （相似度 >= review 阈值）即跳过建单，并把该需求标记为关联原单。
    """
    raw_ids = payload.get("requirement_ids") or []
    ids = list(dict.fromkeys(int(item) for item in raw_ids))
    if not ids:
        raise HTTPException(400, "requirement_ids 不能为空")

    settings = get_settings()
    results: list[dict] = []
    synced = duplicates = skipped = failed = 0

    for rid in ids:
        requirement = db.get(Requirement, rid)
        if requirement is None:
            failed += 1
            results.append({"requirement_id": rid, "action": "failed", "error": "需求不存在"})
            continue
        if requirement.requirement_type in {"noise", "confirmation", "user_error"} or requirement.status == "pending_review":
            skipped += 1
            results.append({"requirement_id": rid, "action": "skipped", "reason": "噪音/确认语/待确认，不建单"})
            continue
        if not jira_sync_needed(db, requirement):
            skipped += 1
            results.append({"requirement_id": rid, "action": "skipped", "reason": "已同步且无变化"})
            continue

        # ---- 硬约束：只对“已拿到 Jira 单号”的候选查重（含本批先建成功的） ----
        # 各群是独立部署：查重限定在需求自己的群内，跨群同名问题各自建单
        own_group = db.scalar(
            select(MessageContext.group_id).where(MessageContext.id == requirement.context_id)
        )
        ranked = _ranked_matches(db, requirement.problem_description, requirement.user_name,
                                 top_k=5, min_score=0.0, group_id=own_group)
        blockers = [
            m for m in ranked["matches"]
            if m["jira_key"]
            and m["matched_requirement_id"] != rid
            and m["id"] != rid
            and m["score"] >= settings.embedding_review_threshold
        ]
        if blockers:
            best = blockers[0]
            if requirement.related_requirement_id is None:
                requirement.related_requirement_id = best["id"]
            ref_no = best.get("ticket_number") or best["id"]
            note = f"批量同步查重：与 需求单 #{ref_no}（{best['jira_key']}）相似度 {best['score']:.2f}，跳过建单"
            requirement.merge_reason = note
            requirement.decision_note = (requirement.decision_note + " | " + note).strip(" |")
            db.commit()
            duplicates += 1
            results.append({
                "requirement_id": rid, "action": "duplicate", "score": best["score"],
                "existing_requirement_id": best["id"], "existing_jira_key": best["jira_key"],
                "reasons": best["reasons"],
            })
            continue

        try:
            if settings.obsidian_enabled:
                stage_requirement_for_obsidian(db, requirement)
            else:
                sync_requirement_to_jira(db, requirement)
            synced += 1
            results.append({"requirement_id": rid, "action": "synced"})
        except (JiraBridgeError, ObsidianTicketError) as exc:
            failed += 1
            db.rollback()
            results.append({"requirement_id": rid, "action": "failed", "error": str(exc)})

    return {"synced": synced, "duplicates_skipped": duplicates,
            "skipped": skipped, "failed": failed, "results": results}


@app.post("/api/jira/sync")
def sync_unsynced_requirements_to_jira(db: Session = Depends(get_db)):
    """Send only new or changed requirements; already synced rows are skipped."""
    requirements = list(db.scalars(select(Requirement).order_by(Requirement.id)).all())
    synced = skipped = failed = 0
    errors: list[dict[str, str | int]] = []
    if get_settings().obsidian_enabled:
        try:
            return sync_via_obsidian(db)
        except (JiraBridgeError, ObsidianTicketError) as exc:
            raise HTTPException(502, str(exc)) from exc

    for requirement in requirements:
        if requirement.requirement_type in {"noise", "confirmation", "user_error"} or requirement.status == "pending_review":
            skipped += 1
            continue
        if not jira_sync_needed(db, requirement):
            skipped += 1
            continue
        try:
            sync_requirement_to_jira(db, requirement)
            synced += 1
        except JiraBridgeError as exc:
            failed += 1
            errors.append({"requirement_id": requirement.id, "error": str(exc)})
    return {"synced": synced, "skipped": skipped, "failed": failed, "errors": errors}


@app.post("/api/jira/repair-fields-comments")
def repair_all_jira_fields_and_comments(db: Session = Depends(get_db)):
    """Force field/comment refresh even when the local payload hash is unchanged.

    Older tickets were created before custom fields were added.  The normal
    sync route intentionally skips unchanged rows, so it cannot repair those
    fields.  This maintenance route always refreshes them and rebuilds the
    marked internal-reply comments.
    """
    requirements = list(db.scalars(select(Requirement).order_by(Requirement.id)).all())
    repaired = skipped = failed = 0
    errors: list[dict[str, str | int]] = []
    for requirement in requirements:
        if requirement.requirement_type in {"noise", "confirmation", "user_error"} or requirement.status == "pending_review":
            skipped += 1
            continue
        link = db.scalar(select(RequirementJiraLink).where(RequirementJiraLink.requirement_id == requirement.id))
        if link is None or not link.jira_key:
            skipped += 1
            continue
        try:
            link.payload_hash = ""
            link.status = "pending"
            db.commit()
            sync_requirement_to_jira(db, requirement)
            repaired += 1
        except (JiraBridgeError, ObsidianTicketError) as exc:
            failed += 1
            errors.append({"requirement_id": requirement.id, "jira_key": link.jira_key, "error": str(exc)})
    return {"repaired": repaired, "skipped": skipped, "failed": failed, "errors": errors}


@app.patch("/api/requirements/{requirement_id}/attachment-links/{attachment_id}")
def decide_requirement_attachment(
    requirement_id: int,
    attachment_id: int,
    payload: AttachmentLinkDecision,
    db: Session = Depends(get_db),
):
    link = db.scalar(
        select(RequirementAttachmentLink).where(
            RequirementAttachmentLink.requirement_id == requirement_id,
            RequirementAttachmentLink.attachment_id == attachment_id,
        )
    )
    if link is None:
        raise HTTPException(404, "该附件不是此需求的候选项")
    link.state = payload.state
    link.reason = payload.reason or ("人工确认" if payload.state == "confirmed" else "人工移除")
    link.decision_source = "manual"
    if payload.state == "confirmed":
        link.confidence = 1.0
        # 确认关联后，同一附件在其他需求上的规则候选一并移除，
        # 避免问题族内多张需求卡重复展示同一份候选附件（2026-11-20 用户反馈）。
        siblings = db.scalars(
            select(RequirementAttachmentLink).where(
                RequirementAttachmentLink.attachment_id == attachment_id,
                RequirementAttachmentLink.requirement_id != requirement_id,
                RequirementAttachmentLink.state == "candidate",
                RequirementAttachmentLink.decision_source != "manual",
            )
        ).all()
        for sibling in siblings:
            sibling.state = "rejected"
            sibling.reason = "附件已确认关联到其他需求"
            sibling.decision_source = "manual"
    db.commit()
    return {"id": link.id, "state": link.state, "decision_source": link.decision_source}


@app.post("/api/requirements/attachment-links/rebuild")
async def rebuild_requirement_attachment_links(db: Session = Depends(get_db)):
    """Recalculate rule candidates while preserving manual decisions and raw evidence."""
    result = rebuild_all_requirement_attachment_candidates(db)
    result.update({f"semantic_{key}": value for key, value in (await review_all_requirement_attachment_candidates(db)).items()})
    db.commit()
    return result


@app.post("/api/attachments/analyze")
def analyze_local_attachments(db: Session = Depends(get_db)):
    """Generate local Office/text summaries for downloaded evidence files."""
    updated = skipped = 0
    for attachment in db.scalars(select(WechatAttachment).where(WechatAttachment.local_path.is_not(None))).all():
        if attachment.analysis_json or (attachment.mime_type or "").startswith("image/"):
            skipped += 1
            continue
        text = wechat_connector._extract_document_text(attachment.local_path)
        if not text:
            skipped += 1
            continue
        attachment.analysis_json = json.dumps({"document_text": text}, ensure_ascii=False)
        updated += 1
    db.commit()
    return {"updated": updated, "skipped": skipped}


@app.get("/api/wechat/status")
def wechat_status(db: Session = Depends(get_db)):
    result = wechat_connector.status()
    result.update(bridge_status(db))
    states = list(db.scalars(select(GroupIngestionState)).all())
    result["backlog_count"] = sum(item.backlog_count or 0 for item in states)
    result["max_capture_delay_seconds"] = max(
        (item.max_capture_delay_seconds or 0.0 for item in states), default=0.0
    )
    result["group_ingestion"] = [
        {
            "group_id": item.group_id,
            "last_saved_sort_seq": item.last_saved_sort_seq,
            "last_message_time": _display_time(item.last_message_time),
            "last_ingested_at": _display_time(item.last_ingested_at),
            "backlog_count": item.backlog_count,
            "last_error": item.last_error,
            "max_capture_delay_seconds": item.max_capture_delay_seconds,
        }
        for item in states
    ]
    return result


@app.get("/api/wechat/completeness")
def wechat_completeness(db: Session = Depends(get_db)):
    """Report raw-ingestion coverage instead of silently hiding drops."""
    messages = list(db.scalars(select(WechatMessage)).all())
    states = {
        item.group_id: item
        for item in db.scalars(select(GroupIngestionState)).all()
    }
    return {
        "messages_saved": len(messages),
        "messages_by_role": {
            role: sum(1 for item in messages if item.sender_role == role)
            for role in ("customer", "internal", "other", "unknown")
        },
        "messages_by_parse_status": {
            status: sum(1 for item in messages if item.parse_status == status)
            for status in sorted({item.parse_status for item in messages})
        },
        "text_only": True,
        "group_states": [
            {
                "group_id": group_id,
                "last_saved_sort_seq": state.last_saved_sort_seq,
                "last_message_time": _display_time(state.last_message_time),
                "last_ingested_at": _display_time(state.last_ingested_at),
                "backlog_count": state.backlog_count,
                "last_error": state.last_error,
                "max_capture_delay_seconds": state.max_capture_delay_seconds,
            }
            for group_id, state in states.items()
        ],
    }


@app.post("/api/requirements/repair")
def repair_requirements(db: Session = Depends(get_db)):
    """Repair legacy duplicate records and dates after collector upgrades."""
    duplicates_removed = deduplicate_requirements(db)
    dates_corrected = repair_requirement_dates(db)
    db.commit()
    return {"duplicates_removed": duplicates_removed, "dates_corrected": dates_corrected}


@app.post("/api/requirements/rebuild")
async def rebuild_detected_requirements(db: Session = Depends(get_db)):
    """Replace old derived requirements; raw messages and attachments remain intact."""
    # Rebuild and live ingestion both rewrite contexts/requirements. Pause the
    # polling thread so a message arriving mid-rebuild cannot merge into a
    # partially reconstructed requirement or reintroduce stale source IDs.
    was_running = bool(wechat_connector.status().get("running"))
    if was_running:
        wechat_connector.stop()
    try:
        return await rebuild_requirements(db)
    finally:
        if was_running:
            try:
                wechat_connector.start(backfill=False)
            except Exception as exc:
                wechat_connector._last_error = str(exc)


@app.post("/api/wechat/sync")
def sync_wechat_groups():
    try:
        result = wechat_connector.sync_groups()
    except Exception as exc:
        raise HTTPException(503, f"微信同步失败：{exc}") from exc
    # 2026-11：群同步后用 contact.db（权威源）刷新全量名册与显示名
    try:
        from .services import sync_group_rosters_from_contact, refresh_member_display_names_from_contact
        sync_group_rosters_from_contact(db)
        refresh_member_display_names_from_contact(db)
    except Exception:
        pass
    return result


@app.post("/api/wechat/start")
def start_wechat_listener():
    try:
        return wechat_connector.start()
    except Exception as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/wechat/stop")
def stop_wechat_listener():
    return wechat_connector.stop()


@app.post("/api/wechat/backfill")
def backfill_wechat_history(payload: BackfillRequest):
    try:
        return wechat_connector.backfill(payload.days, payload.limit)
    except Exception as exc:
        raise HTTPException(503, f"历史消息补抓失败：{exc}") from exc


@app.on_event("shutdown")
def shutdown_wechat_listener():
    wechat_connector.stop()
    obsidian_worker.stop()




@app.on_event("startup")
def resume_wechat_listener():
    # Previously selected groups are resumed automatically. If none exist,
    # the user can select them in the dashboard before starting manually.
    # Run recovery off the event-loop thread because the connector uses a
    # synchronous SQLite reader and asyncio.run() for the existing ingest API.
    import threading

    def _resume() -> None:
        try:
            wechat_connector.start()
        except Exception as exc:
            wechat_connector._last_error = str(exc)

    threading.Thread(target=_resume, name="wechat-resume", daemon=True).start()
    if get_settings().obsidian_enabled and not obsidian_worker.is_alive():
        obsidian_worker.start()
