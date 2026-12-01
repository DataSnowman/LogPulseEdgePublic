export type UploadManifest = {
  contract_version: '1.0.0';
  source_system: 'LogPulseApp';
  synthetic_data: true;
  site_id: string;
  machine_id: string;
  file_name: string;
  media_type: 'text/plain';
  encoding: 'UTF-8';
  log_format: 'logpulse-tab-v1';
  destination: 'rayfin_fabric_sql_database';
  record_handling: 'persist_original_log_line';
  month: string;
};

export type PredictionRecord = {
  machine_id: string;
  site_id: string;
  prediction_timestamp: string;
  preventive_maintenance_probability_14d: number;
  preventive_maintenance_recommended: 0 | 1;
};

export type VersionedPredictionRecord = PredictionRecord & {
  model_version: string;
  scoring_timestamp: string;
};

export type LogRecordRow = {
  id: string;
  record_key: string;
  upload_id: string;
  machine_id: string;
  site_id: string;
  source_file: string;
  line_number: number;
  raw_line: string;
  uploaded_at: Date;
};

export type LogUploadRow = {
  id: string;
  idempotency_key: string;
  file_sha256: string;
  source_system: string;
  site_id: string;
  machine_id: string;
  file_name: string;
  month: string;
  line_count: number;
  state: string;
  uploaded_at: Date;
};
