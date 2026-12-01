import type { rayfinClient } from './rayfinClient';

type UploadData = NonNullable<typeof rayfinClient>['data'];

export const RECORD_FIELDS = [
  'record_key', 'upload_id', 'machine_id', 'site_id', 'source_file', 'line_number', 'raw_line',
] as const;

export function findLogUpload(data: UploadData, idempotencyKey: string) {
  return data.LogUpload
    .select([
      'id', 'file_sha256', 'line_count', 'machine_id', 'site_id',
      'source_system', 'file_name', 'month', 'state',
    ])
    .where({ idempotency_key: { eq: idempotencyKey } })
    .findFirst();
}

export function findLogRecord(data: UploadData, recordKey: string) {
  return data.LogRecord
    .select([...RECORD_FIELDS])
    .where({ record_key: { eq: recordKey } })
    .findFirst();
}
