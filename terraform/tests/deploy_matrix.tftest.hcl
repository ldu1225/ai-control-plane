# Mock-provider apply tests covering default, CMEK (same-region & cross-region), IAP, and internal-LB ingress.
# Catches dynamic for_each / sensitive-value errors and IAM/env regressions that `terraform validate` misses.

mock_provider "google" {}
mock_provider "google-beta" {}

override_data {
  target = data.google_project.this
  values = {
    number     = "123456789012"
    project_id = "demo-hub-proj"
  }
}

override_data {
  target = data.google_secret_manager_secret.caps_api_key
  values = {
    secret_id = "ai-control-plane-caps-api-key"
  }
}

override_data {
  target = data.google_storage_project_service_account.gcs_cmek[0]
  values = {
    email_address = "service-123456789012@gs-project-accounts.iam.gserviceaccount.com"
  }
}

override_data {
  target = data.google_bigquery_default_service_account.bq_cmek[0]
  values = {
    email = "bq-123456789012@bigquery-encryption.iam.gserviceaccount.com"
  }
}

variables {
  project_id        = "demo-hub-proj"
  region            = "asia-northeast3"
  container_image   = "asia-northeast3-docker.pkg.dev/demo-hub-proj/acp/acp:v2"
  caps_api_base_url = "https://caps-api.example.com"
}

run "default_inputs_apply" {
  command = apply

  assert {
    condition     = local.env["PUBLIC_BASE_URL"] == format("https://%s-%s.%s.run.app", "ai-control-plane", "123456789012", var.region)
    error_message = "PUBLIC_BASE_URL must default to the deterministic run.app URL"
  }

  assert {
    condition     = local.env["BIGQUERY_KMS_KEY"] == "" && local.env["KMS_KEY"] == ""
    error_message = "CMEK env vars must be empty when kms_key_name is unset"
  }

  assert {
    condition     = local.env["TRUST_PROXY_HOPS"] == ""
    error_message = "TRUST_PROXY_HOPS must be empty for default INGRESS_TRAFFIC_ALL"
  }

  assert {
    condition = anytrue([
      for r in google_storage_bucket.settings.lifecycle_rule :
      anytrue([
        for c in r.condition :
        c.num_newer_versions == 200 && c.age == 30 && c.with_state == "ARCHIVED"
      ])
    ])
    error_message = "Settings bucket must keep 200 noncurrent versions and 30 days age"
  }

  assert {
    condition = anytrue([
      for r in google_storage_bucket.settings.lifecycle_rule :
      anytrue([
        for c in r.condition :
        c.age == 2 && try(contains(c.matches_prefix, "control-plane/aux/rs_"), false)
      ])
    ])
    error_message = "Settings bucket route-snapshot lifecycle rule must match control-plane/aux/rs_"
  }

  assert {
    condition     = length(google_kms_crypto_key_iam_member.cmek_bigquery) == 0
    error_message = "BigQuery CMEK IAM member must not be created when CMEK is disabled"
  }
}

run "cmek_same_region_grants_bq_agent" {
  command = apply

  variables {
    kms_key_name = "projects/demo-hub-proj/locations/asia-northeast3/keyRings/acp/cryptoKeys/cmek"
  }

  assert {
    condition     = local.env["KMS_KEY"] == "projects/demo-hub-proj/locations/asia-northeast3/keyRings/acp/cryptoKeys/cmek"
    error_message = "KMS_KEY must be passed to Cloud Run"
  }

  assert {
    condition     = local.env["BIGQUERY_KMS_KEY"] == "projects/demo-hub-proj/locations/asia-northeast3/keyRings/acp/cryptoKeys/cmek"
    error_message = "BIGQUERY_KMS_KEY must inherit kms_key_name when locations match"
  }

  assert {
    condition     = length(google_kms_crypto_key_iam_member.cmek_bigquery) == 1
    error_message = "BigQuery encryption service agent must be granted cryptoKeyEncrypterDecrypter"
  }

  assert {
    condition     = google_kms_crypto_key_iam_member.cmek_bigquery[0].member == "serviceAccount:bq-123456789012@bigquery-encryption.iam.gserviceaccount.com"
    error_message = "BigQuery CMEK grant must target the project BigQuery encryption service account"
  }

  assert {
    condition     = google_kms_crypto_key_iam_member.cmek_bigquery[0].crypto_key_id == var.kms_key_name
    error_message = "BigQuery CMEK grant must target the effective BigQuery key"
  }
}

run "cmek_cross_region_dataset_omits_mismatched_key" {
  command = apply

  variables {
    kms_key_name               = "projects/demo-hub-proj/locations/asia-northeast3/keyRings/acp/cryptoKeys/cmek"
    telemetry_dataset_location = "US"
  }

  assert {
    condition     = local.env["BIGQUERY_KMS_KEY"] == ""
    error_message = "BIGQUERY_KMS_KEY must NOT inherit a regional KMS key when dataset location differs"
  }

  assert {
    condition     = length(google_kms_crypto_key_iam_member.cmek_bigquery) == 0
    error_message = "BigQuery CMEK grant must not be created for a mismatched regional key"
  }
}

run "cmek_cross_region_dataset_with_explicit_bq_key" {
  command = apply

  variables {
    kms_key_name               = "projects/demo-hub-proj/locations/asia-northeast3/keyRings/acp/cryptoKeys/cmek"
    telemetry_dataset_location = "US"
    bigquery_kms_key_name      = "projects/demo-hub-proj/locations/us/keyRings/acp/cryptoKeys/bq-cmek"
  }

  assert {
    condition     = local.env["BIGQUERY_KMS_KEY"] == "projects/demo-hub-proj/locations/us/keyRings/acp/cryptoKeys/bq-cmek"
    error_message = "Explicit bigquery_kms_key_name must be wired to BIGQUERY_KMS_KEY"
  }

  assert {
    condition     = length(google_kms_crypto_key_iam_member.cmek_bigquery) == 1 && google_kms_crypto_key_iam_member.cmek_bigquery[0].crypto_key_id == "projects/demo-hub-proj/locations/us/keyRings/acp/cryptoKeys/bq-cmek"
    error_message = "BigQuery encryption service agent must be granted on explicit bigquery_kms_key_name"
  }
}

run "iap_airgap_public_keys_apply" {
  command = apply

  variables {
    enable_iap           = true
    iap_jwks_url         = "https://jwks.internal.example/iap"
    iap_public_keys_json = "{\"kid1\":\"-----BEGIN PUBLIC KEY-----\\nMIIB\\n-----END PUBLIC KEY-----\"}"
  }

  assert {
    condition     = local.env["IAP_JWKS_URL"] == "https://jwks.internal.example/iap"
    error_message = "IAP_JWKS_URL must be wired into Cloud Run env"
  }

  assert {
    condition     = local.env["IAP_PUBLIC_KEYS_JSON"] != ""
    error_message = "IAP_PUBLIC_KEYS_JSON must be wired without breaking dynamic env for_each"
  }
}

run "internal_lb_ingress_sets_trust_proxy_hops_and_public_base_url" {
  command = apply

  variables {
    ingress         = "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"
    public_base_url = "https://ai-cp.example.com/"
  }

  assert {
    condition     = local.env["TRUST_PROXY_HOPS"] == "2"
    error_message = "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER must default TRUST_PROXY_HOPS to 2"
  }

  assert {
    condition     = local.env["PUBLIC_BASE_URL"] == "https://ai-cp.example.com"
    error_message = "PUBLIC_BASE_URL must trim trailing slash and override run.app URL"
  }
}

run "cmek_eu_dataset_matches_europe_kms_location_and_rejects_invalid_eu" {
  command = apply

  variables {
    kms_key_name               = "projects/demo-hub-proj/locations/europe/keyRings/acp/cryptoKeys/cmek"
    telemetry_dataset_location = "EU"
  }

  assert {
    condition     = local.env["BIGQUERY_KMS_KEY"] == "projects/demo-hub-proj/locations/europe/keyRings/acp/cryptoKeys/cmek"
    error_message = "EU BigQuery dataset must match Cloud KMS 'europe' location"
  }

  assert {
    condition     = length(google_kms_crypto_key_iam_member.cmek_bigquery) == 1
    error_message = "BigQuery CMEK grant must be created when EU dataset matches europe KMS key"
  }
}

run "cmek_eu_dataset_rejects_regional_europe_west1_key" {
  command = apply

  variables {
    kms_key_name               = "projects/demo-hub-proj/locations/europe-west1/keyRings/acp/cryptoKeys/cmek"
    telemetry_dataset_location = "EU"
  }

  assert {
    condition     = local.env["BIGQUERY_KMS_KEY"] == ""
    error_message = "EU BigQuery dataset must NOT inherit a regional europe-west1 KMS key"
  }

  assert {
    condition     = length(google_kms_crypto_key_iam_member.cmek_bigquery) == 0
    error_message = "BigQuery CMEK grant must not be created for mismatched europe-west1 key on EU dataset"
  }
}

run "enable_iap_false_without_iap_audience_fails_plan" {
  command = plan

  variables {
    enable_iap   = false
    iap_audience = ""
  }

  expect_failures = [
    google_cloud_run_v2_service.dashboard,
  ]
}

run "enable_iap_false_with_explicit_iap_audience_applies" {
  command = apply

  variables {
    enable_iap   = false
    iap_audience = "/projects/123456789012/global/backendServices/999999999"
  }

  assert {
    condition     = local.env["IAP_AUDIENCE"] == "/projects/123456789012/global/backendServices/999999999"
    error_message = "Explicit iap_audience must be accepted when enable_iap is false"
  }
}
