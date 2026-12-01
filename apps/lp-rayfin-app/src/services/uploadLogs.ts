import type { UploadManifest } from '../contracts';
import { rayfinClient } from './rayfinClient';
import { markUploadComplete } from './uploadCompletion';
import { inspectLogFile, readLogLines, requireUploadablePreview } from './logPreview.ts';
import { uploadMetadataMismatches } from './uploadMetadata.ts';
import { findLogUpload, findLogRecord, RECORD_FIELDS } from './uploadQueries.ts';
import { uploadRecords, type UploadRecord } from './uploadRecords.ts';

export type UploadProgress = {
  completed: number;
  total: number;
};

function asHex(bytes: Uint8Array): string {
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('');
}

async function sha256(value: string | ArrayBuffer): Promise<string> {
  const bytes = typeof value === 'string' ? new TextEncoder().encode(value) : value;
  return asHex(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes)));
}

function validateManifest(manifest: UploadManifest): void {
  if (manifest.contract_version !== '1.0.0' || manifest.source_system !== 'LogPulseApp'
    || manifest.synthetic_data !== true || manifest.destination !== 'rayfin_fabric_sql_database'
    || manifest.record_handling !== 'persist_original_log_line' || manifest.media_type !== 'text/plain'
    || manifest.encoding !== 'UTF-8' || manifest.log_format !== 'logpulse-tab-v1') {
    throw new Error('Upload manifest does not match the LogPulseApp upload contract.');
  }

  if (!/^SITE-[A-Za-z0-9-]+$/.test(manifest.site_id)
    || !/^XR-CHEST-[A-Za-z0-9-]+$/.test(manifest.machine_id)) {
    throw new Error('Enter a site_id and machine_id that match the upload contract.');
  }

  const match = /^device-(\d{4})-(0[1-9]|1[0-2])\.log$/.exec(manifest.file_name);
  if (!match || manifest.month !== `${match[1]}-${match[2]}`) {
    throw new Error('The filename must be device-YYYY-MM.log and match the selected month.');
  }
}

function stableKey(...parts: string[]): Promise<string> {
  return sha256(parts.join('\u0000'));
}

export async function uploadLogFile(
  manifest: UploadManifest,
  file: File,
  onProgress: (progress: UploadProgress) => void,
): Promise<void> {
  if (!rayfinClient) {
    throw new Error('Log uploads are unavailable until the Rayfin API URL and publishable key are configured.');
  }
  if (!rayfinClient.auth.getSession()) {
    throw new Error('Sign in with Fabric before saving log records.');
  }
  validateManifest(manifest);
  if (file.name !== manifest.file_name || file.type && file.type !== 'text/plain') {
    throw new Error('The selected file does not match the manifest filename or media type.');
  }

  const preview = await inspectLogFile(file);
  requireUploadablePreview(preview, manifest.site_id, manifest.machine_id);
  const fileHash = await sha256(await file.arrayBuffer());

  const idempotencyKey = await stableKey(
    manifest.site_id,
    manifest.machine_id,
    manifest.file_name,
    fileHash,
  );
  const existingUpload = await findLogUpload(rayfinClient.data, idempotencyKey);

  const metadataMismatches = (upload: NonNullable<typeof existingUpload>) => uploadMetadataMismatches(
    upload,
    {
      fileHash,
      lineCount: preview.totalLines,
      machineId: manifest.machine_id,
      siteId: manifest.site_id,
      sourceSystem: manifest.source_system,
      fileName: manifest.file_name,
      month: manifest.month,
    },
  );

  if (existingUpload) {
    const mismatches = metadataMismatches(existingUpload);
    if (mismatches.length) {
      throw new Error(
        `An existing upload has the same idempotency key but mismatched ${mismatches.join(', ')}; stopping safely.`,
      );
    }
  }

  let upload = existingUpload;
  if (!upload) {
    const candidateId = crypto.randomUUID();
    try {
      upload = await rayfinClient.data.LogUpload.create({
        id: candidateId,
        idempotency_key: idempotencyKey,
        file_sha256: fileHash,
        source_system: manifest.source_system,
        site_id: manifest.site_id,
        machine_id: manifest.machine_id,
        file_name: manifest.file_name,
        month: manifest.month,
        line_count: preview.totalLines,
        state: 'UPLOADING',
        uploaded_at: new Date(),
      });
    } catch (error) {
      upload = await findLogUpload(rayfinClient.data, idempotencyKey).catch(() => null);
      if (!upload) {
        throw error;
      }
    }
    const mismatches = metadataMismatches(upload);
    if (mismatches.length) {
      throw new Error(
        `A concurrent upload created mismatched ${mismatches.join(', ')} metadata; stopping safely.`,
      );
    }
  }

  const uploadId = upload.id;
  const completionClient = rayfinClient;
  async function* records(): AsyncGenerator<UploadRecord> {
    for await (const { rawLine, lineNumber } of readLogLines(file)) {
      yield {
        record_key: await stableKey(uploadId, String(lineNumber), rawLine),
        upload_id: uploadId,
        machine_id: manifest.machine_id,
        site_id: manifest.site_id,
        source_file: manifest.file_name,
        line_number: lineNumber,
        raw_line: rawLine,
      };
    }
  }
  const confirmedLines = await uploadRecords(records(), {
    async readPage(keys, cursor) {
      let query = completionClient.data.LogRecord
        .select([...RECORD_FIELDS])
        .where({ record_key: { in: keys } })
        .orderBy({ record_key: 'asc' })
        .first(keys.length);
      if (cursor) query = query.after(cursor);
      return query.executePaginated();
    },
    find: (key) => findLogRecord(completionClient.data, key),
    create: (record) => completionClient.data.LogRecord.create(record),
  }, (completed) => onProgress({ completed, total: preview.totalLines }));
  await markUploadComplete(upload.state, confirmedLines, preview.totalLines,
    () => completionClient.data.LogUpload.update({ id: uploadId }, { state: 'COMPLETE' }));
}

export { validateManifest };
