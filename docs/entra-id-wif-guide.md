# Microsoft Entra ID (Workforce Identity Federation) 연동 가이드

> **English summary** - Verified setup notes, empirically measured GCP platform limits, and Entra ID security group sync guidance for `ai-control-plane` (`v2.13.3+`) with `gcp-ai-usage-caps-api` (`v1.12.2+`).

## 1. AI Control Plane `v2.13.3` Entra ID / WIF 지원 요약

* **대소문자 구분 주체 완전 분리**: `Alice.Kim@Example.Com` 과 `alice.kim@example.com` 같은 대소문자 충돌 WIF 주체는 사용량, 차단, 개인 한도, 드로어, 대량 작업(`bulk_user_action`), 그리고 `settings.json` 단일 저장소의 `paidBudget` / `creditMonth`(선택적 `rawPrincipal` 태그)까지 서로 섞이지 않고 독립적으로 관리됩니다.
* **UI 입력 보완**: 조직도 멤버 수동 입력(`maxlength: 2000`), 개인 한도 추가 및 개인 쿼터 조회 입력(`type="text"`, `maxlength: 700`, `autocomplete="off"`, `spellcheck="false"`, `autocapitalize="none"`)에서 254자 초과 WIF URI 및 `#EXT#`·`|` 문자가 브라우저 검증에 걸리지 않습니다.
* **호환성 및 롤백 주의**: 기존 `v2.13.2` 의 `rawPrincipal` 없는 `settings.json` 예외 레코드는 단일 WIF 사용자일 때 읽기 시 자동 인식되며, 다음 쓰기 시 `rawPrincipal` 이 영구 보강됩니다. 대소문자 충돌 상태에서는 모호한 레거시 레코드가 어느 쪽 쌍둥이에도 잘못 적용되지 않습니다. 단, 대소문자 충돌 쌍둥이 두 명 모두 `settings.json` 에 예외 레코드를 가진 상태에서 `v2.13.2` 로 롤백하면 구버전 `sanitize_governance` 가 첫 번째 레코드만 남기고 `rawPrincipal` 을 제거(두 번째 쌍둥이 레코드 손실)하므로 롤백 전 `settings.json` 을 백업하세요.

## 2. 실측된 GCP 플랫폼 한도 및 주의사항

| 항목 | 실측 결과 | 운영 권고 |
|---|---|---|
| `google.subject` 최대 길이 | **127 UTF-8 바이트** (128B 시 STS `400 invalid_request`) | 긴 UPN / B2B `#EXT#` 계정이 있으면 `oid`(UUID, 36B) 매핑을 검토하세요. |
| SAML `google.groups` 클레임 | **최대 400개** (401개 시 STS `400 invalid_request`) | Entra 토큰 한도(SAML 150 / OIDC 200) 초과 시 `--extra-attributes-type=azure-ad-groups-*` (MS Graph, 최대 400그룹) 또는 SCIM 2.0 을 사용하세요. |
| WIF SCIM 2.0 (`iamscim.googleapis.com`) | **Gemini Enterprise·Looker 전용** (Gemini Platform IAM 미적용), 풀당 1테넌트, 테넌트당 최대 2토큰, `baseUri` 에 `?aadOptscim062020` 포함 | `GET /Groups/{id}` 가 `members` 를 반환하지 않고 `filter=members eq "<id>"` 도 `400 invalidFilter` 입니다. 그룹 멤버 한도 동기화에는 `iamscim` 이 아니라 아래 Microsoft Graph 푸시 방식을 사용하세요. |
| IAM Deny v2 그룹 주체 | `principalSet://iam.googleapis.com/locations/global/workforcePools/<POOL>/group/<ID>` 가 `deniedPrincipals` / `exceptionPrincipals` 모두 동작 | 감사 로그에는 개별 `principalSubject` 만 기록되므로 개인/공유 한도 집계를 위해 그룹 멤버 목록 동기화가 필요합니다. |
| Web SSO | OIDC Code (`POST /token` + `GET /userinfo` 병합) 및 SAML 2.0 HTTP-POST (`InResponseTo`) 모두 `auth.cloud.google` → `console.cloud.google` 검증 완료 | Entra 앱 Redirect URI / ACS URL 을 `https://auth.cloud.google/signin-callback/locations/global/workforcePools/<POOL>/providers/<PROVIDER>` 로 정확히 등록하세요. |
| Entra UPN / 그룹 필터 / 이름 | UPN 로컬 파트 최대 **64자**, 동일 테넌트 대소문자 중복 `400`; `azure-ad-groups-id` 는 `securityEnabled=true` 그룹만 조회; 프로바이더 `--display-name` 최대 **32자** | M365 기본 그룹(`securityEnabled=false`)은 제외되며, 중첩 그룹 추가 직후 `transitiveMembers` 는 약 5~15초 복제 지연이 있을 수 있습니다. |

## 3. Entra ID 보안 그룹 동기화

* **Cloud Identity 병행 환경**: Entra Provisioning(또는 GCDS) → Google Group → Caps API 그룹의 `google_group` 연결(매시간 자동 동기화).
* **순수 Entra ID + WIF 환경**: `gcp-ai-usage-caps-api` 의 `scripts/sync_entra_group.py` 를 사용해 Microsoft Graph `transitiveMembers`(읽기 전용 `GroupMember.Read.All` + `User.Read.All`)를 Caps API `PATCH /v1/groups/{id}`(`users:write` 스코프 키)로 주기 동기화합니다. 상세 명령과 SAML/OIDC 프로바이더 예시는 `gcp-ai-usage-caps-api` 의 `docs/entra-id-wif-guide.md` 를 참고하세요.

## 4. 실제 Microsoft 365 E5 / Entra ID 테넌트 실환경 검증 결과 (2026-12-28)

`ai-control-plane` `v2.13.3` 와 `gcp-ai-usage-caps-api` `v1.12.2` 를 실제 Microsoft 365 E5 / Entra ID 테넌트에 연결해 **코드 결함 0건(무변경)**으로 검증했습니다.

* **205개 보안 그룹 OIDC overage (`>200`) E2E**: `securityEnabled=true` 보안 그룹 205개에 속한 계정에 대해 **205개 중 1개 그룹에만** `roles/aiplatform.user` 를 부여한 뒤 `--extra-attributes-type=azure-ad-groups-id` 로 실제 Entra ID OIDC 로그인 → `gemini-helium:generateContent` **`HTTP 200` (`1.9s`)**, Cloud Audit Logs `principalSubject` 원문 기록(`principalEmail: null`).
* **그룹 IAM Deny v2 & 예외 복구**: 205개 중 2번째 보안 그룹 차단 **`HTTP 403` (`84.3s`)** → 개별 `principalSubject` `exceptionPrincipals` 추가 후 **`HTTP 200` (`97.0s`)** 복구.
* **Microsoft Graph 그룹 동기화 & `identity.py` 정합성**: 실 Graph `@odata.nextLink` 9페이지(17명, 혼합 대소문자 UPN 보존), 중첩 보안 그룹, `--include-disabled`, 빈 그룹 fail-closed, `caps:read` `403` / `users:write` `200` 멱등 적용, Caps API / Control Plane `identity.py` 파싱 및 SQL 앵커(`subject/([^\s]+)$`) 일치 확인.
* **미실행 선택 항목**: 실제 Entra ID 테넌트 측 SAML 2.0 Enterprise Application(XML 연동; GCP SAML 2.0 경로 자체는 별도 실환경 검증 완료)과 Conditional Access 정책은 선택 확인 항목입니다.
