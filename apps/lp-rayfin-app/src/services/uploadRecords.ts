import type { LogRecordRow } from '../contracts.ts';

export type UploadRecord = Omit<LogRecordRow, 'id' | 'uploaded_at'>;

type RecordPage = {
  items: UploadRecord[];
  hasNextPage: boolean;
  endCursor?: string;
};

type RecordStore = {
  readPage: (keys: string[], cursor?: string) => Promise<RecordPage>;
  find: (key: string) => Promise<UploadRecord | null>;
  create: (record: UploadRecord & { uploaded_at: Date }) => Promise<unknown>;
};

const WINDOW_SIZE = 100;
const CONCURRENT_WRITES = 1;
const VERIFICATION_ATTEMPTS = 5;
const VERIFICATION_DELAYS_MS = [500, 1000, 2000, 4000];

function delay(milliseconds: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, milliseconds));
}

function matchesRecord(record: UploadRecord, expected: UploadRecord): boolean {
  return record.record_key === expected.record_key
    && record.raw_line === expected.raw_line
    && record.upload_id === expected.upload_id
    && record.line_number === expected.line_number
    && record.machine_id === expected.machine_id
    && record.site_id === expected.site_id
    && record.source_file === expected.source_file;
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

async function findExisting(
  records: UploadRecord[], store: RecordStore,
): Promise<Map<string, UploadRecord>> {
  const keys = records.map((record) => record.record_key);
  const requested = new Set(keys);
  const existing = new Map<string, UploadRecord>();
  const cursors = new Set<string>();
  let cursor: string | undefined;

  if (requested.size !== records.length) {
    throw new Error('Duplicate record keys in the upload window; upload stopped.');
  }
  while (true) {
    const page = await store.readPage(keys, cursor);
    for (const record of page.items) {
      if (!requested.has(record.record_key) || existing.has(record.record_key)) {
        throw new Error('Unexpected or duplicate record key while verifying existing records; upload stopped.');
      }
      existing.set(record.record_key, record);
    }
    if (!page.hasNextPage) break;
    if (!page.endCursor || cursors.has(page.endCursor)) {
      throw new Error('Existing-record pagination did not advance; upload stopped.');
    }
    cursor = page.endCursor;
    cursors.add(cursor);
  }
  return existing;
}

async function createRecord(record: UploadRecord, store: RecordStore): Promise<void> {
  try {
    await store.create({ ...record, uploaded_at: new Date() });
  } catch (writeError) {
    // A failed response may still represent a committed write or a concurrent duplicate.
    let duplicate: UploadRecord | null = null;
    let verificationSucceeded = false;
    const readErrors: unknown[] = [];
    for (let attempt = 0; attempt < VERIFICATION_ATTEMPTS; attempt++) {
      try {
        duplicate = await store.find(record.record_key);
        verificationSucceeded = true;
        break;
      } catch (readError) {
        readErrors.push(readError);
        if (attempt < VERIFICATION_ATTEMPTS - 1) {
          await delay(VERIFICATION_DELAYS_MS[attempt]);
        }
      }
    }
    if (!verificationSucceeded) {
      throw new AggregateError([writeError, ...readErrors],
        `Could not confirm line ${record.line_number}: ${errorMessage(writeError)}; verification failed after ${VERIFICATION_ATTEMPTS} attempts: ${readErrors.map(errorMessage).join('; ')}`);
    }
    if (!duplicate) {
      throw new Error(`Saving line ${record.line_number} failed: ${errorMessage(writeError)}`, { cause: writeError });
    }
    if (!matchesRecord(duplicate, record)) {
      throw new Error(`Concurrent provenance conflict at line ${record.line_number}; upload stopped.`, { cause: writeError });
    }
  }
}

export async function uploadRecords(
  records: AsyncIterable<UploadRecord>,
  store: RecordStore,
  onConfirmed: (count: number) => void,
): Promise<number> {
  let confirmed = 0;
  onConfirmed(confirmed);

  async function saveWindow(window: UploadRecord[]): Promise<void> {
    const existing = await findExisting(window, store);
    for (const record of window) {
      const prior = existing.get(record.record_key);
      if (prior && !matchesRecord(prior, record)) {
        throw new Error(`Provenance conflict at line ${record.line_number}; upload stopped.`);
      }
    }

    let next = 0;
    const errors: unknown[] = [];
    async function worker(): Promise<void> {
      while (!errors.length && next < window.length) {
        const record = window[next++];
        try {
          if (!existing.has(record.record_key)) await createRecord(record, store);
          onConfirmed(++confirmed);
        } catch (error) {
          errors.push(error);
        }
      }
    }

    // Workers capture failures so all in-flight operations drain before we reject.
    await Promise.all(Array.from({ length: Math.min(CONCURRENT_WRITES, window.length) }, () => worker()));
    if (errors.length) throw errors[0];
  }

  let window: UploadRecord[] = [];
  for await (const record of records) {
    window.push(record);
    if (window.length === WINDOW_SIZE) {
      await saveWindow(window);
      window = [];
    }
  }
  if (window.length) await saveWindow(window);
  return confirmed;
}
