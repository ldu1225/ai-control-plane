"""Gemini Notebook usage from Cloud Audit data access logs."""

from __future__ import annotations

from .. import identity, timeutil
from ..gcp import GcpError
from ..schema import expr, quote_ident
from ..security import uid_for
from .base import (AUDIT_DATA_ACCESS, bucket_or_sentinel, bucket_values, human_sql, iso, period_sql,
                   range_params, split_rollup, to_int)

PROMPT_METHOD = "google.cloud.notebooklm.v1main.NotebookService.GenerateFreeFormStreamed"


def audit_fields(src, alias="t"):
    s = src.schema
    p_email = expr(alias, s, "protopayload_auditlog.authenticationInfo.principalEmail",
                   "protoPayload.authenticationInfo.principalEmail", cast="STRING")
    p_subj = expr(alias, s, "protopayload_auditlog.authenticationInfo.principalSubject",
                  "protoPayload.authenticationInfo.principalSubject", cast="STRING")
    if p_subj:
        s_low = "LOWER(%s)" % p_subj
        subj_expr = (
            "IF((STARTS_WITH(%s, '%s') OR STARTS_WITH(%s, '%s') OR STARTS_WITH(%s, 'principal://agents.')), %s, NULL)"
            % (s_low, identity.WORKFORCE_PREFIX, s_low, identity.GOOGLE_SUBJECT_PREFIX, s_low, p_subj)
        )
        principal = ("COALESCE(NULLIF(%s, ''), %s)" % (p_email, subj_expr)) if p_email else subj_expr
    else:
        principal = p_email
    return {
        "service": expr(alias, s, "protopayload_auditlog.serviceName", "protoPayload.serviceName", cast="STRING"),
        "method": expr(alias, s, "protopayload_auditlog.methodName", "protoPayload.methodName", cast="STRING"),
        "resource": expr(alias, s, "protopayload_auditlog.resourceName", "protoPayload.resourceName", cast="STRING"),
        "principal": principal,
        "code": expr(alias, s, "protopayload_auditlog.status.code", "protoPayload.status.code", cast="INT64"),
        "message": expr(alias, s, "protopayload_auditlog.status.message", "protoPayload.status.message",
                        cast="STRING"),
        "ip": expr(alias, s, "protopayload_auditlog.requestMetadata.callerIp",
                   "protoPayload.requestMetadata.callerIp", cast="STRING"),
        "agent": expr(alias, s, "protopayload_auditlog.requestMetadata.callerSuppliedUserAgent",
                      "protoPayload.requestMetadata.callerSuppliedUserAgent", cast="STRING"),
        "response": expr(alias, s, "protopayload_auditlog.responseJson", "protoPayload.responseJson", cast="STRING"),
        "ts": "%s.%s" % (alias, quote_ident(src.time_column())),
    }


def nb_ctes(src, start_param="prev_start_ts"):
    f = audit_fields(src)
    if not (f["service"] and f["method"] and f["principal"]):
        return None
    resource = f["resource"] or "CAST(NULL AS STRING)"
    code_expr = f["code"] or "CAST(NULL AS INT64)"
    ok_cond = "(code IS NULL OR code = 0)" if f["code"] else "TRUE"
    norm_p = identity.sql_case_safe_person_key(f["principal"])
    ctes = [
        src.cte("da_src", start=start_param),
        ("nb_raw AS (SELECT %s AS ts, %s AS email, %s AS method, %s AS resource, %s AS code "
         "FROM da_src t WHERE LOWER(%s) = 'discoveryengine.googleapis.com' AND STARTS_WITH(LOWER(%s), 'google.cloud.notebooklm.'))"
         % (f["ts"], norm_p, f["method"], resource, code_expr, f["service"], f["method"])),
        ("nb AS (SELECT ts, email, method, REGEXP_EXTRACT(resource, r'notebooks/([^/]+)') AS notebook, "
         "IF(LOWER(method) = '%s' AND %s, CONCAT(LOWER(IFNULL(resource, '')), '|', IFNULL(email, ''), '|', CAST(ts AS STRING)), NULL) AS prompt_key "
         "FROM nb_raw WHERE %s)" % (PROMPT_METHOD.lower(), ok_cond, human_sql("email"))),
    ]
    return ctes


def nb_totals(ctx, src, rng):
    ctes = nb_ctes(src)
    if ctes is None:
        return None
    sql = ("WITH %s\nSELECT period, bucket, COUNT(DISTINCT prompt_key) AS prompts, COUNT(DISTINCT email) AS users, "
           "COUNT(DISTINCT notebook) AS notebooks\nFROM (SELECT nb.*, %s AS period, %s AS bucket FROM nb)\n"
           "GROUP BY ROLLUP(period, bucket)" % (",\n".join(ctes), period_sql("ts"), bucket_or_sentinel("ts")))
    return split_rollup(ctx.query(sql, range_params(rng), "notebooklm"))


def summary(ctx):
    rng = ctx.range
    out = {"kpis": {"notebooks": {"value": None, "previous": None}, "activeUsers": {"value": None, "previous": None},
                    "prompts": {"value": None, "previous": None}},
           "activity": None, "topUsers": None}
    src = ctx.audit_source(AUDIT_DATA_ACCESS)
    if src is None:
        if ctx.audit_dataset_ready() and not ctx.has_transient_warning():
            ctx.add_source("bigquery:%s" % ctx.audit_dataset)
            zeros = [0] * len(rng.buckets())
            return {
                "kpis": {"notebooks": {"value": 0, "previous": 0},
                         "activeUsers": {"value": 0, "previous": 0},
                         "prompts": {"value": 0, "previous": 0}},
                "activity": timeutil.timeline(rng, [
                    timeutil.series("prompts", "Prompts", list(zeros)),
                    timeutil.series("activeUsers", "Active users", list(zeros)),
                ]),
                "topUsers": [],
            }
        return out
    if nb_ctes(src) is None:
        ctx.warn(src.label, "unsupported_schema", "Audit log fields were not found in the table schema.")
        return out

    def top():
        ctes = nb_ctes(src, start_param="start_ts")
        sql = ("WITH %s,\n_u AS (SELECT email, COUNT(DISTINCT prompt_key) AS prompts, "
               "COUNT(DISTINCT notebook) AS notebooks, MAX(ts) AS last_active FROM nb GROUP BY email "
               "HAVING prompts > 0)\nSELECT email, prompts, notebooks, last_active, "
               "COUNT(*) OVER (PARTITION BY LOWER(email)) AS case_variants FROM _u "
               "ORDER BY prompts DESC, email LIMIT 25"
               % ",\n".join(ctes))
        return ctx.query(sql, range_params(rng, with_prev=False), "notebooklm")

    res = ctx.run({"kpi": lambda: nb_totals(ctx, src, rng), "top": top})
    ok, value = res["kpi"]
    if ok:
        totals, buckets = value
        cur, prev = totals.get("cur", {}), totals.get("prev", {})
        out["kpis"] = {"notebooks": {"value": to_int(cur.get("notebooks")), "previous": to_int(prev.get("notebooks"))},
                       "activeUsers": {"value": to_int(cur.get("users")), "previous": to_int(prev.get("users"))},
                       "prompts": {"value": to_int(cur.get("prompts")), "previous": to_int(prev.get("prompts"))}}
        out["activity"] = timeutil.timeline(rng, [
            timeutil.series("prompts", "Prompts", bucket_values(rng, buckets, "prompts")),
            timeutil.series("activeUsers", "Active users", bucket_values(rng, buckets, "users"))])
        ctx.add_source(src.label)
    else:
        ctx.warn_error(src.label, value, "Gemini Notebook audit logs")
    ok, rows = res["top"]
    if ok:
        from . import caps_governance
        wif_col = caps_governance.colliding_wif_lower_from_rows(rows, "email")
        top_users = []
        for r in rows:
            if r.get("email") and to_int(r.get("prompts")) > 0:
                disp, p_uid = caps_governance.display_principal_and_uid(
                    r["email"], colliding_lower=wif_col, case_variants=r.get("case_variants"))
                top_users.append({"uid": p_uid, "email": disp, "prompts": to_int(r.get("prompts")),
                                  "notebooks": to_int(r.get("notebooks")), "lastActive": iso(r.get("last_active"))})
        out["topUsers"] = top_users
    else:
        ctx.warn_error(src.label, rows, "Gemini Notebook audit logs")
    return out
