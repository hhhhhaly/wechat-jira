import json
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx

from .config import Settings
from .departments import DEPARTMENTS, infer_department, normalize_department
from .requirement_categories import infer_requirement_category, normalize_requirement_category


@dataclass
class Extraction:
    is_requirement: bool
    requirements: list[dict[str, Any]]
    same_requirement: bool = True
    summary: str = ""
    raw: dict[str, Any] | None = None
    backend: str = "local-rules"
    error_message: str = ""


class RequirementExtractor:
    """Use the configured company endpoint when available, otherwise safe local rules."""

    _remote_disabled_until = 0.0

    @staticmethod
    def _response_text(body: dict[str, Any]) -> str:
        if isinstance(body.get("output_text"), str):
            return body["output_text"]
        for output in body.get("output") or []:
            for content in output.get("content") or []:
                if isinstance(content.get("text"), str):
                    return content["text"]
        return ""

    @staticmethod
    def _parse_json_response(text: str) -> dict[str, Any]:
        value = text.strip()
        if value.startswith("```"):
            value = re.sub(r"^```(?:json)?\s*|\s*```$", "", value, flags=re.I)
        data = json.loads(value)
        if not isinstance(data, dict):
            raise ValueError("LLM response must be a JSON object")
        return data

    def __init__(self, settings: Settings):
        self.settings = settings

    def _chat_completions_url(self) -> str:
        url = self.settings.llm_base_url.rstrip("/")
        if url.endswith("/chat/completions"):
            return url
        if url.endswith("/v1"):
            return f"{url}/chat/completions"
        return f"{url}/v1/chat/completions"

    def _responses_url(self) -> str:
        url = self.settings.llm_base_url.rstrip("/")
        return url if url.endswith("/responses") else f"{url}/responses"

    async def _request_remote_json(self, prompt: dict[str, Any]) -> dict[str, Any]:
        headers = {"Content-Type": "application/json"}
        if self.settings.llm_api_key:
            headers["Authorization"] = f"Bearer {self.settings.llm_api_key}"

        if self.settings.llm_api_style == "responses":
            payload: dict[str, Any] = {"input": json.dumps(prompt, ensure_ascii=False)}
            if self.settings.llm_model:
                payload["model"] = self.settings.llm_model
            async with httpx.AsyncClient(timeout=self.settings.llm_timeout_seconds) as client:
                response = await client.post(self._responses_url(), json=payload, headers=headers)
                response.raise_for_status()
                body = response.json()
            text = self._response_text(body)
        else:
            system_prompt = "你是一个严格输出 JSON 格式的助手，不要输出任何 JSON 以外的内容。"
            payload = {
                "model": self.settings.llm_model or "deepseek-chat",
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
                ],
                "response_format": {"type": "json_object"},
                "temperature": 0.1,
            }
            async with httpx.AsyncClient(timeout=self.settings.llm_timeout_seconds) as client:
                response = await client.post(self._chat_completions_url(), json=payload, headers=headers)
                response.raise_for_status()
                body = response.json()
            if body.get("choices"):
                text = body["choices"][0].get("message", {}).get("content", "")
            else:
                text = self._response_text(body)

        if not text:
            raise ValueError("LLM response did not contain output text")
        return self._parse_json_response(text)

    async def route_discussion(
        self,
        message_text: str,
        recent_tail: list[dict[str, Any]],
        open_requirements: list[dict[str, Any]],
        examples: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """讨论路由器：判定新消息属于哪个进行中需求。

        返回 {"target": "NEW"|"NOISE"|"<需求内部id>", "role": str,
              "confidence": float, "reason": str}。
        失败时抛异常，由调用方按“按新需求处理”显式降级。
        """
        prompt = {
            "task": (
                "你是客户支持群的讨论路由器。判断这条新消息与哪个进行中的需求相关："
                "是某需求的补充说明、对顾问提问的回答、全新问题，还是无关寒暄。只返回 JSON。"
            ),
            "rules": {
                "target_must_be": "NEW 或 NOISE 或 open_requirements 中列出的某个 id（不得编造）",
                "supplement_definition": "消息在补充/追问/催促某个已有需求的细节 → target=该需求id, role=supplement",
                "consultant_reply_definition": "消息是在回答顾问此前的提问 → target=该需求id, role=consultant_reply",
                "evidence_definition": "消息是在提供顾问索要的资料/数据/截图/测试记录/日志 → target=该需求id, role=evidence（这是证据补充，不是新需求）",
                "new_issue_definition": "消息提出新的问题/请求，与列出的需求都不同 → target=NEW, role=new_issue",
                "noise_definition": "寒暄、表情、纯确认（好的/收到）→ target=NOISE",
                "unsure_rule": "无法确定时 confidence 必须低于 0.5，并在 reason 说明疑点",
            },
            "new_message": message_text,
            "recent_tail": recent_tail,
            "open_requirements": open_requirements,
            **({"historical_examples": {
                "note": "团队过往的判定先例，保持一致口径",
                "examples": examples,
            }} if examples else {}),
            "output_schema": {
                "target": "NEW | NOISE | open_requirements 中的 id 字符串",
                "role": "supplement | consultant_reply | evidence | new_issue | noise",
                "confidence": "0 到 1 的数字",
                "reason": "简要中文理由",
            },
        }
        data = await self._request_remote_json(prompt)
        target = str(data.get("target") or "NEW").strip()
        role = str(data.get("role") or "new_issue").strip()
        try:
            confidence = max(0.0, min(1.0, float(data.get("confidence", 0.0))))
        except (TypeError, ValueError):
            confidence = 0.0
        reason = str(data.get("reason") or "")[:300]
        return {"target": target, "role": role, "confidence": confidence, "reason": reason}

    async def extract(
        self,
        messages: list[dict[str, Any]],
        previous_summary: str = "",
        trigger_source_message_id: str = "",
        user_error_cases: list[dict[str, Any]] | None = None,
        confirmed_cases: list[dict[str, Any]] | None = None,
    ) -> Extraction:
        if self.settings.llm_base_url and time.monotonic() >= self._remote_disabled_until:
            try:
                return await self._remote(messages, previous_summary, trigger_source_message_id,
                                          user_error_cases=user_error_cases,
                                          confirmed_cases=confirmed_cases)
            except Exception as exc:
                # Avoid blocking every incoming message while the relay is down.
                type(self)._remote_disabled_until = (
                    time.monotonic() + self.settings.llm_failure_cooldown_seconds
                )
                fallback = self._local(messages, trigger_source_message_id)
                fallback.backend = "local-fallback"
                fallback.error_message = f"{type(exc).__name__}: {exc}"[:1000]
                return fallback
        fallback = self._local(messages, trigger_source_message_id)
        if self.settings.llm_base_url:
            fallback.backend = "local-fallback"
            fallback.error_message = "LLM relay is temporarily in cooldown after a failed request"
        return fallback

    def _local(self, messages: list[dict[str, Any]], trigger_source_message_id: str = "") -> Extraction:
        # [本地规则保持不变，略作调整，作为降级方案]
        customers = [m for m in messages if m.get("sender_role") == "customer"]
        internal_context = [m for m in messages if m.get("sender_role") == "internal" and m.get("message_type", "text") == "text"]
        if not customers:
            return Extraction(False, [], summary="")
        triggered = [
            m for m in customers
            if not trigger_source_message_id or m.get("source_message_id") == trigger_source_message_id
        ]
        if trigger_source_message_id and not triggered:
            return Extraction(False, [], summary="")
        trigger = triggered[-1]
        trigger_content = str(trigger.get("content") or "").strip()
        anaphoric = bool(re.search(r"^(?:那就|那先|这样|这个|这个问题|上面|刚才|之前|继续|还是|也|再)\b|(?:那就|这样|上面|刚才|之前|继续|还是)", re.sub(r"\s+", "", trigger_content)))
        trigger_time = trigger.get("message_time")
        sender_id = trigger.get("sender_id")
        recent = []
        if trigger_time and sender_id:
            try:
                end = datetime.fromisoformat(str(trigger_time).replace("Z", "+00:00"))
                for item in customers:
                    if item.get("sender_id") != sender_id or item.get("message_type", "text") != "text":
                        continue
                    value = datetime.fromisoformat(str(item.get("message_time", "")).replace("Z", "+00:00"))
                    if 0 <= (end - value).total_seconds() <= 300:
                        recent.append(item)
            except (TypeError, ValueError):
                recent = []
        triggered = recent or triggered
        if anaphoric and trigger_time:
            try:
                end = datetime.fromisoformat(str(trigger_time).replace("Z", "+00:00"))
                expanded = []
                for item in messages:
                    if item.get("message_type", "text") != "text":
                        continue
                    try:
                        item_time = datetime.fromisoformat(str(item.get("message_time", "")).replace("Z", "+00:00"))
                    except (TypeError, ValueError):
                        continue
                    if item_time > end or (end - item_time).total_seconds() > 900:
                        continue
                    if item.get("sender_role") in {"customer", "internal"}:
                        expanded.append(item)
                triggered = expanded or triggered
            except (TypeError, ValueError):
                pass
        text_messages = [m for m in triggered if m.get("message_type", "text") == "text"]
        meaningful = [
            m for m in triggered
            if "分享的文件" not in (m.get("content") or "")
            and "撤回这句" not in (m.get("content") or "")
            and "撤回了" not in (m.get("content") or "")
        ]
        selected = text_messages or meaningful or customers
        customer_text = "\n".join(m["content"] for m in selected).strip()
        nearby_internal = []
        for item in internal_context:
            if not trigger_time:
                nearby_internal.append(item)
                continue
            try:
                delta = abs(
                    (
                        datetime.fromisoformat(str(item.get("message_time", "")).replace("Z", "+00:00"))
                        - datetime.fromisoformat(str(trigger_time).replace("Z", "+00:00"))
                    ).total_seconds()
                )
            except (TypeError, ValueError):
                continue
            if delta <= 86400:
                nearby_internal.append(item)
        text = "\n".join([customer_text] + [str(m.get("content") or "") for m in nearby_internal]).strip()
        triggers = (
            "希望", "需要", "能否", "能不能", "是否可以", "请增加", "请支持",
            "无法", "问题", "不方便", "建议", "帮忙", "看下", "报错", "错位",
            "异常", "失败", "不足", "不扣", "锁定", "删除", "卡住",
        )
        acknowledgement = ("收到", "好的", "可以的", "我看看", "晚一点", "在路上", "确认一下", "没问题", "这个没问题")
        compact_trigger = re.sub(r"\s+", "", trigger_content)
        if compact_trigger.startswith(acknowledgement):
            return Extraction(False, [], summary=text[-2000:])
        consultation = bool(re.search(r"(?:怎么|如何|哪里|怎样).*(?:操作|使用|设置|配置|查看|导出|上传|下载)", compact_trigger))
        compact_text = re.sub(r"\s+", "", text)
        if not consultation and (not any(t in text for t in triggers) or compact_text.startswith(acknowledgement)):
            return Extraction(False, [], summary=text[-2000:])
        topic_groups = {
            "inventory": ("库存", "料", "分配", "锁定", "扣掉", "扣减"),
            "label": ("标签", "SN", "序列号"),
            "address": ("地址", "任务单", "包装任务"),
            "export": ("导出", "下载", "上传", "表格"),
        }

        def signatures(value: str) -> set[str]:
            return {name for name, words in topic_groups.items() if any(word.lower() in value.lower() for word in words)}

        chunks: list[tuple[str, list[dict[str, Any]]]] = []
        current_text = ""
        current_messages: list[dict[str, Any]] = []
        for candidate in selected:
            content = str(candidate.get("content") or "").strip()
            if not content:
                continue
            pieces = [p.strip(" ，。；;\n") for p in re.split(r"(?:另外|此外|同时|还有|其次|\||｜)", content) if p.strip()]
            for piece in pieces:
                new_topics = signatures(piece)
                old_topics = signatures(current_text)
                unrelated = bool(new_topics and old_topics and new_topics.isdisjoint(old_topics))
                if current_text and unrelated:
                    chunks.append((current_text, current_messages))
                    current_text, current_messages = "", []
                current_text = f"{current_text} {piece}".strip()
                if candidate not in current_messages:
                    current_messages.append(candidate)
        if current_text:
            chunks.append((current_text, current_messages))
        requirements = []
        for customer in dict.fromkeys(m.get("sender_id") for m in triggered if m.get("sender_role") == "customer"):
            customer_chunks = [
                (chunk, chunk_messages)
                for chunk, chunk_messages in chunks
                if any(m.get("sender_id") == customer for m in chunk_messages)
                and (
                    not trigger_source_message_id
                    or any(m.get("source_message_id") == trigger_source_message_id for m in chunk_messages)
                )
            ]
            for chunk, chunk_messages in customer_chunks:
                customer_parts = [str(item.get("content") or "").strip() for item in chunk_messages if item.get("sender_role") == "customer"]
                customer_chunk = " ".join(part for part in customer_parts if part).strip() or chunk
                compact = re.sub(r"\s+", "", chunk)
                chunk_is_consultation = bool(re.search(r"(?:怎么|如何|哪里|怎样).*(?:操作|使用|设置|配置|查看|导出|上传|下载)", compact))
                if len(compact) < 8 or compact.startswith(acknowledgement) or (not chunk_is_consultation and not any(t in compact for t in triggers)):
                    continue
                factories = re.findall(r"工厂\s*([A-Za-z一二三四五六七八九十0-9]+)", chunk)
                requirements.append({
                    "problem_description": customer_chunk,
                    "factories": [f"工厂{f}" for f in factories] or [self.settings.default_factory],
                    "department": infer_department(str(customer_chunk) + "\n" + str(chunk)),
                    "customer_sender_id": customer,
                    "source_message_ids": [m.get("source_message_id") for m in chunk_messages if m.get("sender_id") == customer],
                    "requirement_type": "consultation" if chunk_is_consultation else "requirement_candidate",
                    "category": infer_requirement_category(customer_chunk),
                    "urgency": "high" if any(word in chunk for word in ("紧急", "马上", "今天", "尽快", "阻塞")) else "medium",
                    "missing_information": [],
                    "trigger_text": customer_chunk,
                    "confidence": 0.45,
                })
        return Extraction(True, requirements, summary=text[-2000:])

    @staticmethod
    def _user_error_prompt_section(
        cases: list[dict[str, Any]] | None,
    ) -> dict[str, Any] | None:
        """历史操作问题先例：few-shot 让模型学会区分“使用问题”与“系统需求”。"""
        if not cases:
            return None
        return {
            "note": (
                "以下历史反馈最终确认为客户操作问题/主数据/配置问题，而非系统缺陷需求。"
                "新消息若出现类似模式（填错字段、主数据未维护、权限未开、操作顺序错误等），"
                "对应 requirement 必须返回 requirement_type='user_error'，"
                "它不是系统缺陷，不需要修复系统。"
            ),
            "examples": cases,
        }

    async def _remote(
        self, messages: list[dict[str, Any]], previous_summary: str,
        trigger_source_message_id: str, user_error_cases: list[dict[str, Any]] | None = None,
        confirmed_cases: list[dict[str, Any]] | None = None,
    ) -> Extraction:
        prompt = {
            "task": "你是资深客户成功经理和需求分析师。微信群聊中，客户的需求往往由多条短消息、疑问句、甚至情绪化表达碎片化组成。你需要从嘈杂的对话中，精准提炼并概括出连贯的业务需求。只返回 JSON。",
            "rules": {
                "split_distinct_requirements": True,
                "one_requirement_per_customer": False,
                "detect_subtext_complaints_comparisons_and_requests": True,
                "classify_consultation_confirmation_and_noise": True,
                "set_is_requirement_true_for_requirement_candidate_or_consultation": True,
                
                # —— 合并与拆分规则（2026-11 修正：先切分，后合并）——
                "merge_only_continuations_of_the_same_request": True, # 只合并同一请求的补充说明/追问/重新表述
                "split_distinct_business_objects_or_faults": "不同业务对象（单号/料号/JOB名/库位）或不同故障必须拆成多条 requirements，禁止合并成一条综合描述",
                "never_merge_different_requirements_into_one_summary": True, # 同客户同时间段提出的不同问题必须分开输出
                "merge_anaphoric_continuations_with_relevant_recent_context": True,
                "combine_fragments_of_the_same_request_only": True, # 仅当多条碎片消息属于同一请求（同实体/同故障/明确指代延续）时才合并成一整段语义

                # —— 核心修改：输出格式限制 ——
                "problem_description_must_be_a_concise_summary": True,
                "problem_description_format_warning": "【绝对禁止】将群聊内容直接拼接为'张三：xxx | 张三：yyy'的格式。必须是你阅读理解后，提炼出的一句通顺、完整的业务需求描述（例如：客户希望能重新执行一次JOB任务，但当前无法执行，需排查原因）。",
                "trigger_text_must_be_original_wording": True, # trigger_text 保持原话，用来溯源
                "do_not_copy_internal_messages_into_problem_description": True, # 绝对不要把内部人员的回复放进需求描述里
                "internal_messages_are_context_only": True, # 内部回复只用来辅助判断需求上下文
                
                "ignore_pure_acknowledgements_emojis_and_file_cards": True,
                "default_factory": self.settings.default_factory,
                "department_policy": "Return one exact allowed department, or an empty string when evidence is insufficient.",
                "do_not_guess_user": True,
                "trigger_message_is_anchor_but_recent_context_may_resolve_pronouns": True,
                "trigger_source_message_id": trigger_source_message_id,
                "customer_messages_are_evidence": True,
                "text_only_mode": True,
                "include_relevant_ocr_and_file_summary": False,
                "ignore_acknowledgements_revoke_notices_and_file_card_boilerplate": True,
                "source_message_ids_must_reference_customer_messages_from_input": True,
                "source_message_ids_must_include_trigger_message": True,
                "same_requirement_is_true_only_for_a_continuation_of_an_existing_request": True,
                "treat_consultations_as_requirements_for_jira": True,
                "classify_each_requirement_into_exactly_one_direction": True,
                "classify_department_from_business_owner_or_affected_team": True,
                "department_may_be_inferred_from_business_objects_and_discussion_even_without_an_explicit_department_name": True,
            },
            "allowed_departments": ["", *DEPARTMENTS],
            "department_rules": {
                "销售": "销售团队提出或销售业务相关。",
                "采购": "采购、供应商、购买流程相关。",
                "MC 发料组": "MC、发料、物料控制相关。",
                "财务": "财务、成本、发票、会计相关。",
                "IT": "明确由 IT 部门处理的基础设施、账号、权限、系统运维。",
                "MFG": "制造/生产/车间/工单/PDA/拣配/转库等业务操作。",
                "金桥MC": "金桥 site 的 MC 或发料业务。",
                "仓库": "仓库、库房、仓储作业相关。",
            },
            "department_semantic_evidence": {
                "MFG": "生产/车间/工单执行/PDA作业/拣配/转库/包装/产线等制造运营讨论。",
                "MC 发料组": "MC、物料控制、发料、料架任务、缺料齐套等物料计划执行讨论。",
                "仓库": "收货、上架、库位、库房、仓储作业等仓库侧讨论。",
                "采购": "采购单、供应商、请购、购买流程等讨论。",
                "销售": "销售订单、客户订单、销售业务、报价等讨论。",
                "财务": "成本、发票、会计、付款、财务核对等讨论。",
                "IT": "账号、权限、系统部署、网络、基础环境、IT运维等讨论。",
                "金桥MC": "金桥 site 的 MC、发料、物料控制相关讨论。",
            },
            "previous_summary": previous_summary,
            "messages": messages,
            "attachment_ocr_note": {
                "rule": "消息的 attachment_content_summary 字段是客户附带图片的 OCR 文字或文件内容摘要。"
                        "其中出现报错信息/工单号/物料号等，据实纳入需求判定与实体提取。",
            },
            **({"confirmed_examples": confirmed_cases} if confirmed_cases else {}),
            **({"user_error_examples": section} if (section := self._user_error_prompt_section(user_error_cases)) else {}),
            "output_schema": {
                "is_requirement": "boolean",
                "same_requirement": "boolean",
                "summary": "string",
                "requirements": [{
                    "problem_description": "string (总结成连贯的话，不要有'姓名：'前缀，不要用 | 拼接)",
                    "factories": ["string"],
                    "department": "one exact allowed department label (销售, 采购, MC 发料组, 财务, IT, MFG, 金桥MC, 仓库), or empty string when unclear",
                    "customer_sender_id": "string",
                    "source_message_ids": ["string"],
                    "confidence": "number",
                    "requirement_type": "requirement_candidate, consultation, confirmation, noise, or user_error (操作问题，见 user_error_examples)",
                    "category": "bug_fix, enhancement, new_requirement, operation_issue, configuration_issue, or data_issue",
                    "urgency": "high, medium, or low",
                    "missing_information": ["strings"],
                    "trigger_text": "original customer wording (保留原话用 | 拼接是可以的)",
                }],
            },
        }
        data = await self._request_remote_json(prompt)
        return Extraction(
            bool(data.get("is_requirement")),
            data.get("requirements", []),
            bool(data.get("same_requirement", True)),
            data.get("summary", ""),
            data,
            backend=(
                "remote-responses"
                if self.settings.llm_api_style == "responses"
                else "remote-chat-completions"
            ),
        )

    async def classify_requirement_department(
        self,
        *,
        content: str,
        requirement_summary: str,
        current_department: str = "",
        sender_role: str = "",
        context_messages: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Infer the owning/affected department from discussion semantics."""
        from .departments import DEPARTMENTS, normalize_department

        prompt = {
            "task": "根据最新讨论内容和近期上下文，判断这个需求应归属哪个部门。只返回 JSON。",
            "allowed_departments": list(DEPARTMENTS),
            "requirement": {
                "summary": requirement_summary,
                "current_department": current_department or None,
            },
            "message": {
                "sender_role": sender_role,
                "content": content,
            },
            "recent_context": context_messages or [],
            "rules": {
                "infer_department_from_business_process_and_affected_team": True,
                "department_may_be_inferred_without_an_explicit_department_name": True,
                "use_discussion_context_to_resolve_abbreviations_and_pronouns": True,
                "sender_role_is_context_not_permission": True,
                "only_choose_one_exact_allowed_department_or_null": True,
                "do_not_choose_it_for_every_system_issue": True,
                "do_not_choose_mfg_unless_manufacturing_operation_or_owner_is_supported": True,
                "distinguish_mc_material_control_from_shop_floor_mfg": True,
                "return_low_confidence_when_ambiguous": True,
                "reason_must_be_short_chinese": True,
            },
            "semantic_examples": {
                "工单执行/PDA作业/产线拣配": "MFG",
                "发料/料架任务/物料控制/MC": "MC 发料组",
                "库房/仓储/收货上架": "仓库",
                "采购单/供应商/请购": "采购",
                "销售订单/销售业务": "销售",
                "发票/成本/会计": "财务",
                "金桥的MC或发料": "金桥MC",
                "账号/权限/基础环境": "IT",
            },
            "output_schema": {
                "department": "one exact allowed department label or null",
                "confidence": "number from 0 to 1",
                "reason": "short Chinese explanation",
            },
        }
        try:
            data = await self._request_remote_json(prompt)
        except Exception:
            return None
        department = normalize_department(data.get("department"))
        if not department:
            return None
        try:
            confidence = max(0.0, min(1.0, float(data.get("confidence", 0.0))))
        except (TypeError, ValueError):
            confidence = 0.0
        if confidence < 0.70:
            return None
        return {
            "department": department,
            "confidence": confidence,
            "reason": str(data.get("reason") or "根据讨论内容判断部门。")[:1000],
        }

    async def extract_ticket_status(
        self,
        *,
        content: str,
        requirement_summary: str,
        current_status: str | None = None,
        sender_role: str = "",
        context_messages: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Confirm and normalize a possible Jira status transition.

        The caller applies a cheap lexical gate before invoking this method. A
        deterministic official-label fallback remains available if the model is
        unavailable or returns malformed JSON.
        """
        from .ticket_statuses import STATUS_DEFINITIONS, detect_status, normalize_status_key, staff_confirms_resolved

        local = detect_status(content)
        if not self.settings.llm_base_url:
            if (
                not local
                or local.confidence < self.settings.ticket_status_confidence_threshold
                or (local.status.key == "resolved" and not staff_confirms_resolved(sender_role, content))
            ):
                return None
            return {
                "is_status_update": True,
                "status_key": local.status.key,
                "confidence": local.confidence,
                "reason": f"本地规则匹配到“{local.matched_text}”。",
            }

        phrase_guide = [
            "In progress：我看一下 / 看下 / 正在看 / 排查中 / debug / 打断点 / 我们测试看看 / 在测试环境调整",
            "Resolved：工作人员明确说：问题已解决 / 已解决 / 已修复 / 处理完成 / 测试通过",
            "Waiting for customer test：你也可以测测 / 麻烦你测试 / 等用户测试",
            "Waiting for customer response：等你确认 / 等客户回复 / 等反馈",
            "Waiting for transporting to P：节后传P / 后续传P / 准备上传P",
            "Already transported to P：已经传P / 已经上传P",
            "Waiting for issue recur：先观察一下 / 等待复现 / 下次发生再看",
            "Awaiting user approval for transporting：等用户审批后上传 / 待用户审批",
            "Cancelled：这个工单已取消",
        ]
        prompt = {
            "task": "根据最新微信群消息和近期上下文，推断这个 Jira 需求/Ticket 当前应处于哪个状态。只返回 JSON。",
            "allowed_statuses": [
                {"key": item.key, "jira_name": item.jira_name, "label": item.label}
                for item in STATUS_DEFINITIONS
            ],
            "ticket": {
                "summary": requirement_summary,
                "current_status": current_status,
            },
            "message": {
                # Sender role is context only. Both customer and internal
                # messages may prove that the requirement has progressed.
                "sender_role": sender_role,
                "content": content,
            },
            "recent_context": context_messages or [],
            "common_chat_phrases": phrase_guide,
            "rules": {
                "only_choose_one_allowed_status_key_or_null": True,
                "infer_current_stage_from_latest_message_plus_recent_context": True,
                "sender_role_is_not_a_permission_check_except_resolved": True,
                "resolved_requires_internal_staff_explicit_confirmation": True,
                "customer_ok_or_thanks_is_not_resolved": True,
                "internal_messages_can_prove_in_progress_or_waiting_states": True,
                "internal_explicit_resolution_confirmation_is_required_for_resolved": True,
                "ongoing_debug_test_or_investigation_means_in_progress": True,
                "explicit_future_plan_means_waiting_state_when_applicable": True,
                "do_not_treat_a_question_or_new_feature_request_itself_as_a_status_transition": True,
                "do_not_treat_a_bare_acknowledgement_like_ok_as_a_transition_without_context": True,
                "avoid_cancelling_a_ticket_only_because_a_related_WT_or_subtask_was_cancelled": True,
                "use_exact_jira_status_semantics": True,
                "return_low_confidence_when_ambiguous": True,
                "reason_must_be_short_chinese": True,
            },
            "output_schema": {
                "is_status_update": "boolean",
                "status_key": "one allowed key or null",
                "confidence": "number from 0 to 1",
                "reason": "short Chinese explanation",
            },
        }
        try:
            data = await self._request_remote_json(prompt)
        except Exception:
            if local and local.confidence >= self.settings.ticket_status_confidence_threshold:
                return {
                    "is_status_update": True,
                    "status_key": local.status.key,
                    "confidence": local.confidence,
                    "reason": f"模型不可用，本地规则匹配到“{local.matched_text}”。",
                }
            return None

        if not bool(data.get("is_status_update")):
            return None
        status_key = normalize_status_key(str(data.get("status_key") or ""))
        if not status_key:
            return None
        try:
            confidence = max(0.0, min(1.0, float(data.get("confidence", 0.0))))
        except (TypeError, ValueError):
            confidence = 0.0
        if confidence < self.settings.ticket_status_confidence_threshold:
            return None
        if status_key == "resolved" and not staff_confirms_resolved(sender_role, content):
            return None
        return {
            "is_status_update": True,
            "status_key": status_key,
            "confidence": confidence,
            "reason": str(data.get("reason") or "模型判定为工单状态更新。")[:1000],
        }

    async def classify_requirement_status_discussion_batch(
        self, items: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Batch-infer the current ticket status from full requirement discussions."""
        if not items:
            return []

        from .ticket_statuses import STATUS_DEFINITIONS

        prompt = {
            "task": "根据每个需求的完整讨论上下文，判断该需求当前应处于哪个 Jira 状态。只返回 JSON。",
            "allowed_statuses": [
                {"key": item.key, "jira_name": item.jira_name, "label": item.label}
                for item in STATUS_DEFINITIONS
            ],
            "items": [
                {
                    "id": item["id"],
                    "summary": item["summary"],
                    "current_status": item.get("current_status") or None,
                    "category": item.get("category") or None,
                    "latest_message": item.get("latest_message") or None,
                    "discussion": item.get("discussion") or [],
                }
                for item in items
            ],
            "status_semantics": {
                "New": "刚提出、尚未开始处理。",
                "Waiting for support": "已提出/已上报，等待支持人员接手或回复。",
                "In progress": "支持/开发/现场人员已经开始排查、处理、测试或调试。",
                "Resolved": "问题已解决、修复完成、测试通过或业务确认恢复正常。",
                "Cancelled": "该工单或对应业务诉求已被明确取消。",
                "Awaiting user approval for transporting": "等待用户审批后才允许传输/上传。",
                "Waiting for issue recur": "暂时无法复现，等待问题再次出现后继续排查。",
                "Waiting for customer response": "需要客户/用户补充信息、确认或回复后才能继续。",
                "Waiting for transporting to P": "修复/调整已完成，准备或等待传输到 P 环境。",
                "Waiting for customer test": "已完成调整/传输，等待客户或用户测试验证。",
                "Already transported to P": "已经完成传输到 P 环境。",
            },
            "rules": {
                "use_latest_message_plus_full_recent_discussion": True,
                "infer_current_stage_not_only_exact_status_words": True,
                "customer_and_internal_messages_can_both_provide_stage_evidence": True,
                "if_latest_context_shows_active_debug_test_or_handling_choose_in_progress": True,
                "resolved_requires_internal_staff_explicit_confirmation": True,
                "customer_ok_or_thanks_is_not_resolved": True,
                "if_waiting_for_customer_confirmation_choose_waiting_for_customer_response": True,
                "if_waiting_for_user_test_choose_waiting_for_customer_test": True,
                "if_planned_to_transport_later_choose_waiting_for_transporting_to_p": True,
                "if_already_transported_choose_already_transported_to_p": True,
                "do_not_choose_a_status_without_discussion_evidence": True,
                "do_not_choose_cancelled_only_because_a_related_wt_was_cancelled": True,
                "return_null_status_key_when_ambiguous": True,
                "confidence_between_0_and_1": True,
                "id_must_match_input": True,
                "reason_must_be_short_chinese": True,
            },
            "output_schema": {
                "classifications": [{
                    "id": "same input id",
                    "status_key": "one allowed status key or null",
                    "confidence": "number from 0 to 1",
                    "reason": "short Chinese explanation",
                }],
            },
        }
        data = await self._request_remote_json(prompt)
        raw = data.get("classifications") or []
        results = []
        for item in raw:
            status_key = str(item.get("status_key") or "").strip()
            try:
                confidence = max(0.0, min(1.0, float(item.get("confidence", 0.0))))
            except (TypeError, ValueError):
                confidence = 0.0
            results.append({
                "id": item.get("id"),
                "status_key": status_key or None,
                "confidence": confidence,
                "reason": str(item.get("reason") or "")[:500],
            })
        return results

    async def review_attachment_candidates(
        self,
        requirement: dict[str, Any],
        messages: list[dict[str, Any]],
        candidates: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Return only reviewed candidate IDs; never invent an attachment."""
        if not self.settings.llm_base_url or time.monotonic() < self._remote_disabled_until:
            return []
        prompt = {
            "task": "判断候选附件是否是该客户需求的直接证据。只返回 JSON。",
            "requirement": requirement,
            "messages": messages,
            "candidates": candidates,
            "rules": {
                "candidate_ids_are_the_only_allowed_attachment_ids": True,
                "confirm_only_when_the_attachment_directly_supports_the_requirement": True,
                "reject_unrelated_files_even_when_from_the_same_customer": True,
                "use_ocr_and_document_text_when_available": True,
                "return_empty_links_when_not_confident": True,
            },
            "output_schema": {
                "links": [{
                    "attachment_id": "integer from candidates",
                    "decision": "confirmed or rejected",
                    "confidence": "number from 0 to 1",
                    "reason": "short Chinese explanation",
                }],
            },
        }
        try:
            data = await self._request_remote_json(prompt)
        except Exception:
            type(self)._remote_disabled_until = (
                time.monotonic() + self.settings.llm_failure_cooldown_seconds
            )
            return []
        links = data.get("links", [])
        return links if isinstance(links, list) else []
    async def classify_requirement_departments_batch(
        self, items: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Batch-infer departments from requirement summaries and discussion."""
        if not items:
            return []
        if not self.settings.llm_base_url:
            return []

        from .departments import DEPARTMENTS

        prompt = {
            "task": "根据每个需求的讨论内容，判断需求所属部门。只返回 JSON。",
            "allowed_departments": list(DEPARTMENTS),
            "items": [
                {
                    "id": item["id"],
                    "summary": item["summary"],
                    "current_department": item.get("current_department") or "",
                    "category": item.get("category") or "",
                    "recent_discussion": item.get("discussion") or [],
                }
                for item in items
            ],
            "rules": {
                "only_use_exact_allowed_department_labels": True,
                "infer_from_business_process_system_documents_and_discussion": True,
                "sender_role_is_context_not_permission": True,
                "one_department_per_item": True,
                "do_not_default_to_mfg_when_evidence_is_unclear": True,
                "use_blank_when_evidence_is_insufficient": True,
                "distinguish_mfg_shop_floor_from_mc_material_control": True,
                "do_not_choose_it_for_every_system_issue": True,
                "confidence_between_0_and_1": True,
                "reason_must_be_short_chinese": True,
            },
            "output_schema": {
                "classifications": [{
                    "id": "same input id",
                    "department": "one exact allowed department label or empty string",
                    "confidence": "number from 0 to 1",
                    "reason": "short Chinese explanation",
                }],
            },
        }
        data = await self._request_remote_json(prompt)
        raw = data.get("classifications") or []
        results = []
        for item in raw:
            department = str(item.get("department") or "").strip()
            if department not in DEPARTMENTS:
                continue
            try:
                confidence = max(0.0, min(1.0, float(item.get("confidence", 0.0))))
            except (TypeError, ValueError):
                continue
            results.append({
                "id": item.get("id"),
                "department": department,
                "confidence": confidence,
                "reason": str(item.get("reason") or "")[:500],
            })
        return results
