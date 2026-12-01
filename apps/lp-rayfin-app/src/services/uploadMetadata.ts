type UploadMetadata = {
  file_sha256: unknown;
  line_count: unknown;
  machine_id: unknown;
  site_id: unknown;
  source_system: unknown;
  file_name: unknown;
  month: unknown;
  state: unknown;
};

export function uploadMetadataMismatches(
  upload: UploadMetadata,
  expected: {
    fileHash: string;
    lineCount: number;
    machineId: string;
    siteId: string;
    sourceSystem: string;
    fileName: string;
    month: string;
  },
): string[] {
  const mismatches: string[] = [];
  const storedLineCount = typeof upload.line_count === 'number'
    ? upload.line_count
    : typeof upload.line_count === 'string' && upload.line_count.trim()
      ? Number(upload.line_count)
      : Number.NaN;
  if (!Number.isSafeInteger(storedLineCount) || storedLineCount !== expected.lineCount) {
    mismatches.push('line_count');
  }
  if (upload.file_sha256 !== expected.fileHash) mismatches.push('file_sha256');
  if (upload.machine_id !== expected.machineId) mismatches.push('machine_id');
  if (upload.site_id !== expected.siteId) mismatches.push('site_id');
  if (upload.source_system !== expected.sourceSystem) mismatches.push('source_system');
  if (upload.file_name !== expected.fileName) mismatches.push('file_name');
  if (upload.month !== expected.month) mismatches.push('month');
  const state = typeof upload.state === 'string' ? upload.state.trim().toUpperCase() : '';
  if (!['UPLOADING', 'COMPLETE'].includes(state)) mismatches.push('state');
  return mismatches;
}
