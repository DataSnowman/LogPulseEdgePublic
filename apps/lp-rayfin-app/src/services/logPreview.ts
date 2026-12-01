export const MAX_FILE_BYTES = 100 * 1024 * 1024;
export const MAX_LINE_LENGTH = 4000;
export const PREVIEW_LIMIT = 100;
export const SEVERITIES = ['DEBUG', 'INFORMATION', 'NOTICE', 'WARNING', 'ALERT', 'CRITICAL'] as const;
export type Severity = typeof SEVERITIES[number];

export type PreviewEvent = {
  pid: number;
  lineNumber: number;
  rawLine: string;
  timestamp: string;
  severity: Severity;
  source: string;
  operation: string;
  fields: Record<string, string | number | boolean>;
};

export type PreviewResult = {
  fileName: string;
  totalLines: number;
  validLines: number;
  errorCount: number;
  errors: { lineNumber: number; reason: string }[];
  events: PreviewEvent[];
  severityCounts: Record<Severity, number>;
  firstTimestamp: string | null;
  lastTimestamp: string | null;
  machineId: string | null;
  siteId: string | null;
  identityConflict: boolean;
  month: string;
};

export function validateLogFile(file: Pick<File, 'name' | 'size'>): string {
  const match = /^device-(\d{4})-(0[1-9]|1[0-2])\.log$/.exec(file.name);
  if (!match || Number(match[1]) === 0) {
    throw new Error('Choose a file named device-YYYY-MM.log with a valid year and month.');
  }
  if (file.size === 0) throw new Error('The selected log file is empty.');
  if (file.size > MAX_FILE_BYTES) throw new Error('The selected file exceeds the 100 MB (104,857,600-byte) limit.');
  return `${match[1]}-${match[2]}`;
}

function tokenize(fields: string): string[] {
  const tokens: string[] = [];
  let token = '';
  let quote = '';
  let started = false;
  for (let index = 0; index < fields.length; index += 1) {
    const char = fields[index];
    if (char === '\\' && quote !== "'") {
      const next = fields[index + 1];
      if (next === undefined) throw new Error('Incomplete escaped field.');
      if (!quote || next === '"' || next === '\\') {
        token += next;
        index += 1;
      } else {
        token += char;
      }
      started = true;
    } else if (quote) {
      if (char === quote) quote = '';
      else token += char;
    } else if (char === '"' || char === "'") {
      quote = char;
      started = true;
    } else if (/\s/.test(char)) {
      if (started) tokens.push(token);
      token = '';
      started = false;
    } else {
      token += char;
      started = true;
    }
  }
  if (quote) throw new Error('Unclosed quoted field.');
  if (started) tokens.push(token);
  return tokens;
}

export function parseLogLine(rawLine: string, lineNumber: number): PreviewEvent {
  if (rawLine.length > MAX_LINE_LENGTH) throw new Error('Line exceeds the 4,000-character storage limit.');
  const match = /^\s*(\d+)\s+(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})\s+\[([A-Z]+)\]\s+([^:\s]+)::(\S+)(?:\s+(.*?))?\s*$/.exec(rawLine);
  if (!match) throw new Error('Line does not match PID/timestamp/severity/source grammar.');
  const timestamp = match[2];
  const pid = Number(match[1]);
  if (!Number.isSafeInteger(pid)) throw new Error('Invalid process identifier.');
  const date = new Date(`${timestamp.replace(' ', 'T')}Z`);
  if (!Number.isFinite(date.getTime()) || date.toISOString().slice(0, -1).replace('T', ' ') !== timestamp) {
    throw new Error('Invalid timestamp.');
  }
  const severity = SEVERITIES.find((value) => value === match[3]);
  if (!severity) throw new Error('Unsupported severity.');
  const fields: Record<string, string | number | boolean> = Object.create(null);
  for (const token of tokenize(match[6] ?? '')) {
    const equal = token.indexOf('=');
    if (equal < 1) throw new Error('Field is not a named key=value pair.');
    const key = token.slice(0, equal);
    const value = token.slice(equal + 1);
    if (Object.hasOwn(fields, key)) throw new Error(`Duplicate field: ${key}.`);
    if (/^(TRUE|FALSE)$/i.test(value)) fields[key] = value.toUpperCase() === 'TRUE';
    else if (/^-?(?:\d+(?:\.\d*)?|\.\d+)$/.test(value)) {
      const numeric = Number(value);
      if (!Number.isFinite(numeric)) throw new Error(`Invalid numeric value: ${key}.`);
      fields[key] = numeric;
    } else fields[key] = value;
  }
  return { pid, lineNumber, rawLine, timestamp, severity, source: match[4], operation: match[5], fields };
}

export async function* readLogLines(
  file: Blob,
  onProgress: (bytes: number) => void = () => {},
  signal?: AbortSignal,
): AsyncGenerator<{ rawLine: string; lineNumber: number; tooLong: boolean }> {
  const decoder = new TextDecoder('utf-8', { fatal: true });
  const chunkSize = 256 * 1024;
  let carry = '';
  let discarded = false;
  let lineNumber = 0;
  let lineStarted = false;
  for (let offset = 0; offset < file.size; offset += chunkSize) {
    signal?.throwIfAborted();
    const end = Math.min(offset + chunkSize, file.size);
    const bytes = await file.slice(offset, end).arrayBuffer();
    signal?.throwIfAborted();
    let text: string;
    try {
      text = decoder.decode(bytes, { stream: end < file.size });
    } catch {
      throw new Error('The log file contains invalid UTF-8; no file was saved.');
    }
    let start = 0;
    while (start < text.length) {
      const newline = text.indexOf('\n', start);
      const stop = newline < 0 ? text.length : newline;
      const fragment = text.slice(start, stop);
      lineStarted = true;
      if (!discarded) {
        carry += fragment;
        if (carry.length > MAX_LINE_LENGTH + 1) {
          carry = carry.slice(0, MAX_LINE_LENGTH + 1);
          discarded = true;
        }
      }
      if (newline < 0) break;
      const rawLine = carry.endsWith('\r') ? carry.slice(0, -1) : carry;
      yield { rawLine, lineNumber: ++lineNumber, tooLong: discarded || rawLine.length > MAX_LINE_LENGTH };
      carry = '';
      discarded = false;
      lineStarted = false;
      start = newline + 1;
    }
    onProgress(end);
  }
  if (lineStarted) {
    const rawLine = carry.endsWith('\r') ? carry.slice(0, -1) : carry;
    yield { rawLine, lineNumber: ++lineNumber, tooLong: discarded || rawLine.length > MAX_LINE_LENGTH };
  }
}

export async function inspectLogFile(
  file: File,
  onProgress?: (bytes: number) => void,
  signal?: AbortSignal,
): Promise<PreviewResult> {
  const month = validateLogFile(file);
  const result: PreviewResult = {
    fileName: file.name, month, totalLines: 0, validLines: 0, errorCount: 0,
    errors: [], events: [], severityCounts: { DEBUG: 0, INFORMATION: 0, NOTICE: 0, WARNING: 0, ALERT: 0, CRITICAL: 0 },
    firstTimestamp: null, lastTimestamp: null, machineId: null, siteId: null, identityConflict: false,
  };
  const eventIds = new Set<string>();
  for await (const line of readLogLines(file, onProgress, signal)) {
    result.totalLines += 1;
    try {
      if (line.tooLong) throw new Error('Line exceeds the 4,000-character storage limit.');
      const event = parseLogLine(line.rawLine, line.lineNumber);
      const { machine_id: machineId, site_id: siteId, event_id: eventId, event_code: eventCode } = event.fields;
      if (typeof machineId !== 'string' || !/^XR-CHEST-[A-Za-z0-9-]+$/.test(machineId)
        || typeof siteId !== 'string' || !/^SITE-[A-Za-z0-9-]+$/.test(siteId)) {
        throw new Error('Missing or invalid machine_id/site_id.');
      }
      if (typeof eventCode !== 'string' || !/^SIM-.+/.test(eventCode)) {
        throw new Error('Only synthetic SIM- event codes are supported.');
      }
      if (event.timestamp.slice(0, 7) !== month) throw new Error('Timestamp month differs from the filename.');
      if (result.machineId && (machineId !== result.machineId || siteId !== result.siteId)) {
        result.identityConflict = true;
        throw new Error('Conflicting machine_id/site_id in a single-device log.');
      }
      if (eventId !== undefined) {
        if (typeof eventId !== 'string' || !eventId) throw new Error('Invalid event_id.');
        if (eventIds.has(eventId)) throw new Error(`Duplicate event_id: ${eventId}.`);
        eventIds.add(eventId);
      }
      result.machineId = machineId;
      result.siteId = siteId;
      result.validLines += 1;
      result.severityCounts[event.severity] += 1;
      if (!result.firstTimestamp || event.timestamp < result.firstTimestamp) result.firstTimestamp = event.timestamp;
      if (!result.lastTimestamp || event.timestamp > result.lastTimestamp) result.lastTimestamp = event.timestamp;
      let low = 0;
      let high = result.events.length;
      while (low < high) {
        const middle = (low + high) >>> 1;
        const prior = result.events[middle];
        if (prior.timestamp > event.timestamp || prior.timestamp === event.timestamp && prior.lineNumber > event.lineNumber) low = middle + 1;
        else high = middle;
      }
      if (low < PREVIEW_LIMIT) result.events.splice(low, 0, event);
      if (result.events.length > PREVIEW_LIMIT) result.events.pop();
    } catch (cause) {
      result.errorCount += 1;
      if (result.errors.length < PREVIEW_LIMIT) {
        result.errors.push({ lineNumber: line.lineNumber, reason: cause instanceof Error ? cause.message : String(cause) });
      }
    }
  }
  if (!result.totalLines) throw new Error('The selected log file has no records.');
  result.events.sort((a, b) => b.timestamp.localeCompare(a.timestamp) || b.lineNumber - a.lineNumber);
  if (result.identityConflict) {
    result.machineId = null;
    result.siteId = null;
  }
  return result;
}

export function requireUploadablePreview(result: PreviewResult, siteId: string, machineId: string): void {
  if (result.errorCount || !result.validLines || result.identityConflict) {
    throw new Error(`The file has ${result.errorCount} invalid lines; no rows were uploaded.`);
  }
  if (result.machineId !== machineId || result.siteId !== siteId) {
    throw new Error('The file machine/site identifiers do not match the upload manifest; no rows were uploaded.');
  }
}
