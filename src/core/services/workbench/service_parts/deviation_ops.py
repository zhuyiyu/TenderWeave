"""Deviation confirmation, generation, editing and sync methods (S2.08)."""

from __future__ import annotations

from typing import Any

from core.errors import InvalidInputError
from core.models import ActorContext, Scope
from core.services.workbench.repository import json_load, new_id


class DeviationOpsMixin:
    _emit_workspace_event: Any
    _is_model_unavailable: Any
    _require_model: Any
    deviations: Any
    repo: Any

    def deviation_view(self, scope: Scope, actor: ActorContext, **kwargs) -> dict[str, Any]:
        return self.deviations.view(scope, actor, **kwargs)

    def confirm_deviation_settings(self, scope: Scope, actor: ActorContext, body: Any = None, /, **kwargs: Any) -> dict[str, Any]:
        from core.services.workbench.deviation.confirmation import confirm_deviation_settings
        return confirm_deviation_settings(self.repo, scope, actor, self._deviation_option_dict(body, kwargs))

    def get_deviation_confirmation(self, scope: Scope, actor: ActorContext, /, **kwargs: Any) -> dict[str, Any]:
        from core.services.workbench.deviation.confirmation import get_deviation_confirmation
        return get_deviation_confirmation(self.repo, scope, actor)

    def confirm_tender_scope(self, scope: Scope, actor: ActorContext, body: Any = None, /, **kwargs: Any) -> dict[str, Any]:
        from core.services.workbench.deviation.confirmation import confirm_tender_scope
        return confirm_tender_scope(self.repo, scope, actor, self._deviation_option_dict(body, kwargs))

    def get_tender_scope_confirmation(self, scope: Scope, actor: ActorContext, /, **kwargs: Any) -> dict[str, Any]:
        from core.services.workbench.deviation.confirmation import get_tender_scope_confirmation
        return get_tender_scope_confirmation(self.repo, scope, actor)

    def export_chapter_p2p(self, scope: Scope, actor: ActorContext, body: Any = None, /, **kwargs: Any) -> dict[str, Any]:
        from core.services.workbench.deviation.confirmation import SCOPE_KIND, _load_active, _normalize_scope, require_answer_write_confirmation
        from core.services.workbench.p2p_export import export_chapter_p2p, parse_responses_config
        opts = self._deviation_option_dict(body, kwargs)
        missing = [k for k in ("source_docx", "responses", "out") if not opts.get(k)]
        if missing:
            raise InvalidInputError(f"缺少点对点导出参数: {', '.join(missing)}", field=missing[0])
        cid, domain = opts.get("confirmation_id"), opts.get("domain")
        with self.repo.open_readonly(scope, actor) as (_, conn, _repo):
            active = _load_active(conn, scope, SCOPE_KIND) or {}
        gate_actor = ActorContext(operator=str(active.get("confirmed_by_subject") or actor.operator), actor_type="human")
        record = require_answer_write_confirmation(self.repo, scope, gate_actor, confirmation_id=cid, domain=domain)
        cfg = parse_responses_config(opts["responses"])
        declared, _text = _normalize_scope(cfg.get("scope"))
        record = require_answer_write_confirmation(
            self.repo, scope, gate_actor, confirmation_id=str(record.get("confirmation_id") or ""),
            domain=domain, requested_scope=declared or ["all"])
        return export_chapter_p2p(
            source_docx=opts["source_docx"], responses=cfg, out=opts["out"],
            bidder_role=opts.get("bidder_role"), table_mode=opts.get("table_mode"),
            force_row_by_row=bool(opts.get("force_row_by_row")), scope=scope, actor=actor,
            confirmation_id=str(record.get("confirmation_id") or ""),
            confirmed_scope_items=list(record.get("scope_items") or ["all"]),
            formal=bool(opts.get("formal") or opts.get("profile") == "formal" or opts.get("delivery") == "formal"))

    @staticmethod
    def _deviation_option_dict(body: Any, extra: dict[str, Any]) -> dict[str, Any]:
        base = body.model_dump() if hasattr(body, "model_dump") else (dict(body) if isinstance(body, dict) else {})
        return {**base, **{k: v for k, v in extra.items() if v is not None}}

    @staticmethod
    def _row_gate_domain(requested: Any, actual: str | None) -> str | None:
        req = str(requested or "").strip().casefold()
        real = str(actual or "").strip().casefold() or None
        if req == "all":
            req = "both"
        if real and req in {"technical", "commercial"} and real in {"technical", "commercial"} and req != real:
            from core.services.workbench.deviation.confirmation import _fail

            raise _fail("table_kind_mismatch", "目标行所属域与请求域不一致，已拒绝写入", "deviation_four_items",
                        table_kind=real, requested_domain=req)
        return real or (req if req not in {"", "none"} else None)

    def _require_deviation_confirmation(self, scope: Scope, actor: ActorContext) -> None:
        from core.services.workbench.deviation.confirmation import require_deviation_write_confirmation
        require_deviation_write_confirmation(self.repo, scope, actor)

    @staticmethod
    def _request_dict(body: Any) -> dict[str, Any]:
        if hasattr(body, "model_dump"):
            return body.model_dump(mode="json")
        return dict(body) if isinstance(body, dict) else {}

    def _deviation_write_gate(self, scope: Scope, actor: ActorContext, *, conn: Any = None, body: Any = None,
                              domain: str | None = None, req_ids: list[str] | None = None,
                              check_all: bool = False, confirmation_id: str | None = None) -> dict[str, Any]:
        from core.services.workbench.deviation.confirmation import require_deviation_write_confirmation
        request = self._request_dict(body) if body is not None else {}
        value = domain if domain is not None else request.get("domain")
        if value == "all":
            value = "both"
        cid = confirmation_id or request.get("confirmation_id")
        return require_deviation_write_confirmation(
            self.repo, scope, actor, conn=conn, confirmation_id=cid, domain=value,
            req_ids=req_ids, check_all=check_all)

    @staticmethod
    def _row_scope_info(conn: Any, scope: Scope, row_id: str) -> tuple[str | None, str | None]:
        row = conn.execute(
            "SELECT d.req_id, c.domain FROM deviation_current c LEFT JOIN deviation_rows_v11 d "
            "ON d.project_id=c.project_id AND d.lot_id=c.lot_id AND d.row_id=c.row_id "
            "AND d.revision=c.current_revision WHERE c.project_id=? AND c.lot_id=? AND c.row_id=?",
            (scope.project_id, scope.lot_id, row_id)).fetchone()
        if row is None:
            return None, None
        return (str(row["req_id"]) if row["req_id"] else None), (str(row["domain"] or "") or None)

    @classmethod
    def _rows_scope_info(cls, conn: Any, scope: Scope, row_ids: list[str]) -> tuple[list[str], str | None]:
        req_ids: list[str] = []
        domains: set[str] = set()
        for row_id in row_ids:
            req_id, domain = cls._row_scope_info(conn, scope, row_id)
            if req_id and req_id not in req_ids:
                req_ids.append(req_id)
            if domain:
                domains.add(domain)
        if len(domains) == 1:
            return req_ids, next(iter(domains))
        return req_ids, ("both" if len(domains) > 1 else None)

    def _readonly_row_scope(self, scope: Scope, actor: ActorContext, row_ids: list[str]) -> tuple[list[str], str | None]:
        if not row_ids:
            return [], None
        with self.repo.open_readonly(scope, actor) as (_, conn, _repo):
            return self._rows_scope_info(conn, scope, row_ids)

    def _all_row_req_ids(self, scope: Scope, actor: ActorContext, conn: Any = None) -> list[str]:
        def _query(active_conn: Any) -> list[str]:
            rows = active_conn.execute(
                "SELECT DISTINCT d.req_id FROM deviation_current c JOIN deviation_rows_v11 d "
                "ON d.project_id=c.project_id AND d.lot_id=c.lot_id AND d.row_id=c.row_id "
                "AND d.revision=c.current_revision WHERE c.project_id=? AND c.lot_id=? "
                "AND c.is_deleted=0 AND d.req_id IS NOT NULL",
                (scope.project_id, scope.lot_id)).fetchall()
            return [str(row["req_id"]) for row in rows if str(row["req_id"])]
        if conn is not None:
            return _query(conn)
        with self.repo.open_readonly(scope, actor) as (_, ro_conn, _repo):
            return _query(ro_conn)

    def _batch_row_ids(self, scope: Scope, actor: ActorContext, batch_id: str, conn: Any = None) -> list[str]:
        def _query(active_conn: Any) -> list[str]:
            row = active_conn.execute(
                "SELECT members_json FROM deviation_edit_batches WHERE project_id=? AND lot_id=? AND batch_id=?",
                (scope.project_id, scope.lot_id, batch_id)).fetchone()
            members = json_load(row["members_json"], []) if row is not None else []
            return [str(item.get("row_id")) for item in members if isinstance(item, dict) and item.get("row_id")]
        if conn is not None:
            return _query(conn)
        with self.repo.open_readonly(scope, actor) as (_, ro_conn, _repo):
            return _query(ro_conn)

    def set_deviation_readiness(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        request = self._request_dict(body)
        row_ids = [str(item.get("row_id")) for item in request.get("rows") or [] if isinstance(item, dict) and item.get("row_id")]
        req_ids, row_domain = self._readonly_row_scope(scope, actor, row_ids)
        domain, cid = self._row_gate_domain(request.get("domain"), row_domain), request.get("confirmation_id")
        self._deviation_write_gate(scope, actor, domain=domain, req_ids=req_ids or None, confirmation_id=cid)
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            self._deviation_write_gate(scope, actor, conn=conn, domain=domain, req_ids=req_ids or None, confirmation_id=cid)
            return self.deviations.set_readiness(scope, actor, body)

    def unmerge_deviation_rows(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        request = self._request_dict(body)
        row_id = str(request.get("row_id") or "")
        req_ids, row_domain = self._readonly_row_scope(scope, actor, [row_id] if row_id else [])
        domain, cid = self._row_gate_domain(request.get("domain"), row_domain), request.get("confirmation_id")
        self._deviation_write_gate(scope, actor, domain=domain, req_ids=req_ids or None, confirmation_id=cid)
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            self._deviation_write_gate(scope, actor, conn=conn, domain=domain, req_ids=req_ids or None, confirmation_id=cid)
            return self.deviations.unmerge(scope, actor, body)

    def generate_deviation(
        self,
        scope: Scope,
        actor: ActorContext,
        operation_key: str | None = None,
        *,
        allow_rule_fallback: bool = True,
        mode: str = "empty",
        response_prefix: str | None = None,
        expected_baseline_revision: int | None = None,
        expected_deviation_revision: int | None = None,
        domain: str | None = None,
        bypass_cache: bool = False,
        resume: bool = False,
        checkpoint_id: str | None = None,
        require_confirmation: bool = False,
        allow_unconfirmed: bool = False,
    ) -> dict[str, Any]:
        del require_confirmation, allow_unconfirmed
        if mode != "empty":
            from core.services.outbound_http import active_engine
            if active_engine() == "agent":
                wcmd = f"tw work prepare -p {scope.project_id} -l {scope.lot_id} --kind deviation.rows"
                raise InvalidInputError(
                    "零 API（默认 agent）模式下偏离表草拟请用 tw work --kind deviation.rows 行包（原模型批跑请显式加 --engine api）",
                    code="AGENT_DEVIATION_USE_WORK", field="mode",
                    details={"kind": "deviation.rows", "next_actions": [{"type": "work_prepare", "command": wcmd, "suggested_command": wcmd, "reason": "宿主零 API 行包起草"}]})
            gate_dom = domain if domain in {"technical", "commercial"} else None
            self._deviation_write_gate(scope, actor, domain=gate_dom, check_all=True)
        if mode == "empty":
            result = self.deviations.generate_frame(scope, actor, operation_key)
            self._emit_workspace_event(scope, actor, "deviation.updated", "deviation", [], {"changed_count": 1})
            return result
        body = {
            "mode": "ai_draft",
            "operation_key": operation_key,
            "response_prefix": response_prefix,
            "expected_baseline_revision": expected_baseline_revision,
            "expected_deviation_revision": expected_deviation_revision,
            "domain": domain,
            "bypass_cache": bool(bypass_cache),
            "allow_rule_fallback": allow_rule_fallback,
            "resume": bool(resume),
            "resume_checkpoint_id": checkpoint_id,
        }
        if not allow_rule_fallback:
            self._require_model("deviation")
        try:
            return self.deviations.generate(scope, actor, body)
        except Exception as exc:
            if not allow_rule_fallback or not self._is_model_unavailable(exc):
                raise
            # Explicit fallback is empty only; no synthetic response text.
            result = self.deviations.generate(scope, actor, {**body, "mode": "empty"})
            result.update({"fallback_mode": "rule_only", "fallback_label": "基础规则兜底模式（非 AI 生成）"})
            return result

    def frame_deviation(self, scope: Scope, actor: ActorContext, body, *,
                        require_confirmation: bool = False, allow_unconfirmed: bool = False) -> dict[str, Any]:
        if body is None:
            return self.generate_deviation(scope, actor, None, allow_rule_fallback=True)
        del require_confirmation, allow_unconfirmed
        mode = getattr(body, "mode", "empty")
        if mode != "empty":
            request_body = self._request_dict(body)
            domain = request_body.get("domain") or getattr(body, "domain", "technical")
            if domain == "all":
                domain = "both"
            row_ids = request_body.get("row_ids") or getattr(body, "row_ids", None) or None
            self._deviation_write_gate(scope, actor, domain=domain, req_ids=list(row_ids) if row_ids else None,
                                       check_all=not bool(row_ids), confirmation_id=request_body.get("confirmation_id"))
        from core.services.outbound_http import active_engine
        allow = getattr(body, "allow_rule_fallback", False)
        if mode == "ai_draft" and active_engine() == "agent":
            raise InvalidInputError("零 API（默认 agent）模式下请用 tw work --kind deviation.rows 起草偏离应答（原路径请显式加 --engine api）", code="AGENT_DEVIATION_USE_WORK", field="mode")
        if mode == "ai_draft" and not allow:
            self._require_model("deviation")
        request = {
            "mode": mode,
            "operation_key": getattr(body, "operation_key", None),
            "expected_baseline_revision": getattr(body, "expected_baseline_revision", None),
            "expected_deviation_revision": getattr(body, "expected_deviation_revision", None),
            "response_prefix": getattr(body, "response_prefix", None),
            "domain": (
                "both" if getattr(body, "domain", "technical") == "all" else getattr(body, "domain", "technical")
            ),
            "row_ids": getattr(body, "row_ids", None),
            "resume": bool(getattr(body, "resume", False)),
            "checkpoint_id": getattr(body, "checkpoint_id", None),
            "resume_checkpoint_id": getattr(body, "checkpoint_id", None),
        }
        try:
            result = self.deviations.generate(scope, actor, request)
        except Exception as exc:
            if not (allow and mode == "ai_draft") or not self._is_model_unavailable(exc):
                raise
            result = self.deviations.generate(scope, actor, {**request, "mode": "empty", "response_prefix": None})
            result.update({"fallback_mode": "rule_only", "fallback_label": "基础规则兜底模式（非 AI 生成）"})
        if allow and mode == "ai_draft" and "fallback_mode" not in result:
            result.update({"fallback_mode": "ai", "fallback_label": None})
        self._emit_workspace_event(scope, actor, "deviation.updated", "deviation", [], {"changed_count": 1})
        with self.repo.open(scope, actor) as (_, conn, _repo):
            receipt = self.repo.create_task(
                conn,
                scope,
                actor,
                kind="deviation_frame",
                zone_id="deviation:frame",
                operation_key=getattr(body, "operation_key", None) or new_id("OP"),
                result=result,
            )
        return receipt

    def create_deviation_row(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        request = self._request_dict(body)
        domain, cid = request.get("domain") or "technical", request.get("confirmation_id")
        self._deviation_write_gate(scope, actor, domain=domain, req_ids=["__manual__"], confirmation_id=cid)
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            self._deviation_write_gate(scope, actor, conn=conn, domain=domain, req_ids=["__manual__"], confirmation_id=cid)
            return self.deviations.create_row(scope, actor, body)

    def unlock_deviation(self, scope: Scope, actor: ActorContext, row_id: str) -> dict[str, Any]:
        return self.deviations.unlock_row(scope, actor, row_id)

    def patch_deviation(self, scope: Scope, actor: ActorContext, row_id: str, body) -> dict[str, Any]:
        request = self._request_dict(body)
        cid = request.get("confirmation_id")
        req_ids, row_domain = self._readonly_row_scope(scope, actor, [row_id])
        domain = self._row_gate_domain(request.get("domain"), row_domain)
        self._deviation_write_gate(scope, actor, domain=domain, req_ids=req_ids or None, confirmation_id=cid)
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            live_req_ids, live_domain = self._rows_scope_info(conn, scope, [row_id])
            live_gate_domain = self._row_gate_domain(request.get("domain"), live_domain)
            self._deviation_write_gate(scope, actor, conn=conn, domain=live_gate_domain or domain,
                                       req_ids=live_req_ids or req_ids or None, confirmation_id=cid)
            result = self.deviations.patch(scope, actor, row_id, body)
        self._emit_workspace_event(scope, actor, "deviation.updated", "deviation", [row_id], {"changed_count": 1})
        return result

    def delete_deviation_rows(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        request = self._request_dict(body)
        row_ids = [str(item) for item in request.get("row_ids") or []]
        req_ids, row_domain = self._readonly_row_scope(scope, actor, row_ids)
        domain, cid = self._row_gate_domain(request.get("domain"), row_domain), request.get("confirmation_id")
        self._deviation_write_gate(scope, actor, domain=domain, req_ids=req_ids or None, confirmation_id=cid)
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            live_req_ids, live_domain = self._rows_scope_info(conn, scope, row_ids)
            live_gate_domain = self._row_gate_domain(request.get("domain"), live_domain)
            self._deviation_write_gate(scope, actor, conn=conn, domain=live_gate_domain or domain,
                                       req_ids=live_req_ids or req_ids or None, confirmation_id=cid)
            return self.deviations.delete_rows(scope, actor, body)

    def restore_deviation_rows(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        request = self._request_dict(body)
        batch_id = str(request.get("deleted_batch_id") or "")
        row_ids = self._batch_row_ids(scope, actor, batch_id) if batch_id else []
        req_ids, row_domain = self._readonly_row_scope(scope, actor, row_ids)
        domain, cid = self._row_gate_domain(request.get("domain"), row_domain), request.get("confirmation_id")
        self._deviation_write_gate(scope, actor, domain=domain, req_ids=req_ids or None, confirmation_id=cid)
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            live_row_ids = self._batch_row_ids(scope, actor, batch_id, conn=conn) if batch_id else []
            live_req_ids, live_domain = self._rows_scope_info(conn, scope, live_row_ids)
            live_gate_domain = self._row_gate_domain(request.get("domain"), live_domain)
            self._deviation_write_gate(scope, actor, conn=conn, domain=live_gate_domain or domain,
                                       req_ids=live_req_ids or req_ids or None, confirmation_id=cid)
            return self.deviations.restore_rows(scope, actor, body)

    def merge_deviation_rows(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        request = self._request_dict(body)
        row_ids = [str(side.get("row_id")) for side in (request.get("left"), request.get("right"))
                   if isinstance(side, dict) and side.get("row_id")]
        req_ids, row_domain = self._readonly_row_scope(scope, actor, row_ids)
        domain, cid = self._row_gate_domain(request.get("domain"), row_domain), request.get("confirmation_id")
        self._deviation_write_gate(scope, actor, domain=domain, req_ids=req_ids or None, confirmation_id=cid)
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            live_req_ids, live_domain = self._rows_scope_info(conn, scope, row_ids)
            live_gate_domain = self._row_gate_domain(request.get("domain"), live_domain)
            self._deviation_write_gate(scope, actor, conn=conn, domain=live_gate_domain or domain,
                                       req_ids=live_req_ids or req_ids or None, confirmation_id=cid)
            return self.deviations.merge_rows(scope, actor, body)

    def deviation_template_view(self, scope: Scope, actor: ActorContext, domain: str = "technical") -> dict[str, Any]:
        spec = self.deviations.template.get_active_spec(scope, actor, domain)
        if not spec.get("spec_id"):
            try:
                spec = self.deviations.template.detect_for_project(scope, actor, domain=domain)
            except Exception:
                pass
        return spec

    def sync_vendor_deviation(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        request = self._request_dict(body)
        row_ids = [str(item.get("row_id")) for item in request.get("rows") or []
                   if isinstance(item, dict) and item.get("row_id")]
        req_ids, row_domain = self._readonly_row_scope(scope, actor, row_ids)
        sync_all = bool(request.get("sync_all")) or (bool(request.get("vendor_id")) and not row_ids)
        if row_ids:
            domain = self._row_gate_domain(request.get("domain"), row_domain)
        else:
            domain = str(request.get("domain") or "").strip() or None
            if domain == "all":
                domain = "both"
        gate_domain = domain or ("both" if sync_all else None)
        if sync_all:
            req_ids.extend(item for item in self._all_row_req_ids(scope, actor) if item not in req_ids)
        cid = request.get("confirmation_id")
        self._deviation_write_gate(scope, actor, domain=gate_domain, req_ids=req_ids or None,
                                   check_all=sync_all, confirmation_id=cid)
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            live_req_ids = list(req_ids)
            if sync_all:
                live_req_ids.extend(item for item in self._all_row_req_ids(scope, actor, conn=conn) if item not in live_req_ids)
            self._deviation_write_gate(scope, actor, conn=conn, domain=gate_domain, req_ids=live_req_ids or None,
                                       check_all=sync_all, confirmation_id=cid)
            return self.deviations.sync_vendor(scope, actor, body, body.operation_key)

    def sync_deviation_vendors(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        vendor_id: str | None = None,
        sync_all: bool = False,
        operation_key: str | None = None,
        domain: str | None = None,
    ) -> dict[str, Any]:
        gate_domain = domain if domain in {"technical", "commercial"} else None
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            from core.services.workbench.deviation.confirmation import require_deviation_write_confirmation
            from core.services.workbench.repository import json_load as _jl
            cand_rows = conn.execute(
                "SELECT c.row_id, c.domain AS row_domain, c.readiness, c.human_locked, d.req_id, d.rich_spans_json "
                "FROM deviation_current c JOIN deviation_rows_v11 d ON d.project_id=c.project_id AND d.lot_id=c.lot_id "
                "AND d.row_id=c.row_id AND d.revision=c.current_revision WHERE c.project_id=? AND c.lot_id=? AND c.is_deleted=0",
                (scope.project_id, scope.lot_id)).fetchall()
            red_reqs: list[str] = []
            for r in cand_rows:
                spans = _jl(r["rich_spans_json"], []) if r["rich_spans_json"] else []
                is_red = str(r["readiness"] or "") in {"red_pending", "needs_vendor_confirm"} or any(isinstance(sp, dict) and sp.get("color") == "red" for sp in (spans or []))
                if not is_red or bool(r["human_locked"]) or not r["req_id"]:
                    continue
                if gate_domain and str(r["row_domain"] or "") != gate_domain:
                    continue
                if str(r["req_id"]) not in red_reqs:
                    red_reqs.append(str(r["req_id"]))
            require_deviation_write_confirmation(
                self.repo, scope, actor, conn=conn, domain=gate_domain, req_ids=red_reqs or None, check_all=False)
            return self.deviations.sync_vendors_auto(
                scope, actor, vendor_id=vendor_id, sync_all=sync_all, operation_key=operation_key,
                domain=gate_domain)
