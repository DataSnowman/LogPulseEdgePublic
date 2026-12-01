import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { LogRecordRow, LogUploadRow, VersionedPredictionRecord } from '../contracts';
import { SEVERITIES } from '../services/logPreview.ts';
import { lakehousePredictionReader } from '../services/predictions';
import { rayfinClient } from '../services/rayfinClient';
import { initializeEmbeddedSignIn, signIn } from '../services/fabricAuth';
import { uploadLogFile, type UploadProgress } from '../services/uploadLogs';
import LogDropZone from './LogDropZone';
import { useLogPreview } from './useLogPreview';

function asDate(value: Date | string): Date {
  return value instanceof Date ? value : new Date(value);
}

function formatDate(value: Date | string): string {
  return asDate(value).toLocaleString();
}

function eventTime(rawLine: string): string | null {
  return /^\s*\d+\s+(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})/.exec(rawLine)?.[1] ?? null;
}

function summarizeDevices(uploads: LogUploadRow[]) {
  const devices = new Map<string, { machine_id: string; site_id: string; last_upload: Date; uploads: number }>();
  for (const upload of uploads) {
    const prior = devices.get(upload.machine_id);
    if (!prior) {
      devices.set(upload.machine_id, {
        machine_id: upload.machine_id, site_id: upload.site_id, last_upload: asDate(upload.uploaded_at), uploads: 1,
      });
    } else {
      prior.uploads += 1;
      if (asDate(upload.uploaded_at) > prior.last_upload) prior.last_upload = asDate(upload.uploaded_at);
    }
  }
  return [...devices.values()].sort((a, b) => a.machine_id.localeCompare(b.machine_id));
}

export default function App() {
  const isOffline = new URLSearchParams(window.location.search).get('preview') === '1';
  const [signedIn, setSignedIn] = useState(false);
  const [localView, setLocalView] = useState(true);
  const [uploads, setUploads] = useState<LogUploadRow[]>([]);
  const [records, setRecords] = useState<LogRecordRow[]>([]);
  const [selectedMachine, setSelectedMachine] = useState('');
  const [prediction, setPrediction] = useState<VersionedPredictionRecord | null>(null);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [progress, setProgress] = useState<UploadProgress | null>(null);
  const [busy, setBusy] = useState(false);
  const eventRequest = useRef(0);
  const preview = useLogPreview(() => {
    setLocalView(true);
    setMessage('');
    setError('');
    setProgress(null);
  });
  const loaded = preview.loaded;
  const result = loaded?.result;
  const devices = useMemo(() => summarizeDevices(uploads), [uploads]);
  const connected = Boolean(rayfinClient) && signedIn && !isOffline;
  const saveAllowed = connected && Boolean(result?.validLines && !result.errorCount && result.machineId && result.siteId)
    && !busy && !preview.pendingFile;

  useEffect(() => {
    if (isOffline) return;
    let active = true;
    void initializeEmbeddedSignIn().then(() => {
      if (active) setSignedIn(Boolean(rayfinClient?.auth.getSession()));
    }).catch((cause: unknown) => {
      if (active) setError(cause instanceof Error ? cause.message : String(cause));
    });
    return () => { active = false; };
  }, [isOffline]);

  const loadOverview = useCallback(async () => {
    if (!rayfinClient || !signedIn || isOffline) return;
    const page = await rayfinClient.data.LogUpload
      .select(['id', 'idempotency_key', 'file_sha256', 'source_system', 'site_id',
        'machine_id', 'file_name', 'month', 'line_count', 'state', 'uploaded_at'])
      .where({ state: { eq: 'COMPLETE' } })
      .orderBy({ uploaded_at: 'desc', id: 'asc' }).first(100).executePaginated();
    setUploads(page.items);
    setSelectedMachine((current) => current || page.items[0]?.machine_id || '');
  }, [signedIn, isOffline]);

  const loadEvents = useCallback(async (machine: string) => {
    const request = ++eventRequest.current;
    if (!machine || !rayfinClient || !signedIn || isOffline) return;
    const page = await rayfinClient.data.LogRecord
      .select(['id', 'record_key', 'upload_id', 'machine_id', 'site_id', 'source_file',
        'line_number', 'raw_line', 'uploaded_at'])
      .where({ machine_id: { eq: machine } })
      .orderBy({ uploaded_at: 'desc', line_number: 'desc', id: 'asc' }).first(100).executePaginated();
    const next = await lakehousePredictionReader.latestForMachine(machine);
    if (eventRequest.current !== request) return;
    setRecords(page.items);
    setPrediction(next.status === 'available' ? next.prediction : null);
  }, [signedIn, isOffline]);

  useEffect(() => {
    eventRequest.current += 1;
    if (!connected || localView) return;
    void loadOverview().catch((cause: unknown) => setError(String(cause)));
  }, [connected, localView, loadOverview]);
  useEffect(() => {
    if (!connected || localView) return;
    setRecords([]);
    setPrediction(null);
    void loadEvents(selectedMachine).catch((cause: unknown) => setError(String(cause)));
  }, [connected, localView, loadEvents, selectedMachine]);

  async function handleSignIn(): Promise<void> {
    setError('');
    try {
      await signIn();
      setSignedIn(true);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    }
  }

  async function handleSave(): Promise<void> {
    if (!saveAllowed || !loaded || !result?.siteId || !result.machineId) {
      setError('Save requires a completely valid log, a configured Rayfin connection, and Fabric sign-in.');
      return;
    }
    setBusy(true);
    setError('');
    setMessage('Validating the full file before any Fabric writes. Saving checks existing records in groups and writes them serially for stability.');
    setProgress(null);
    try {
      await uploadLogFile({
        contract_version: '1.0.0', source_system: 'LogPulseApp', synthetic_data: true,
        site_id: result.siteId, machine_id: result.machineId, file_name: loaded.file.name,
        media_type: 'text/plain', encoding: 'UTF-8', log_format: 'logpulse-tab-v1',
        destination: 'rayfin_fabric_sql_database', record_handling: 'persist_original_log_line', month: result.month,
      }, loaded.file, setProgress);
      setMessage('Save complete. All original lines were processed; re-saving this exact file is idempotent. Use Stored Fabric records to view saved data.');
      setSelectedMachine(result.machineId);
    } catch (cause) {
      setMessage('');
      setError(`Save failed: ${cause instanceof Error ? cause.message : String(cause)}. Some rows may already have been saved; retry the same file safely. The local preview is unchanged.`);
    } finally {
      setBusy(false);
    }
  }

  const visibleEvents = localView
    ? (result?.events ?? []).map((event) => ({
      key: String(event.lineNumber), time: event.timestamp, file: result?.fileName, line: event.lineNumber,
      raw: event.rawLine, severity: event.severity,
    }))
    : records.map((record) => ({
      key: record.id, time: eventTime(record.raw_line) ?? formatDate(record.uploaded_at),
      file: record.source_file, line: record.line_number, raw: record.raw_line, severity: '',
    }));

  return (
    <main className="shell">
      <header className="topbar">
        <div><p className="eyebrow">LogPulse · synthetic pilot</p><h1>Equipment maintenance</h1></div>
        {!signedIn && !isOffline && <button className="secondary" disabled={!rayfinClient} onClick={() => void handleSignIn()}>
          {rayfinClient ? 'Sign in with Fabric' : 'Fabric not configured'}
        </button>}
        {connected && <span className="success">Signed in with Fabric</span>}
      </header>
      <p className="muted" role="status">
        {localView ? 'Local file preview: data stays in browser memory until you explicitly save. Reload clears the preview.'
          : 'Stored Fabric records: authenticated backend data, separate from your local preview.'}
        {isOffline && ' Offline preview mode: Fabric access is disabled.'}
      </p>

      <section className="card">
        <h2>Preview a monthly log</h2>
        <LogDropZone disabled={busy} onFile={(file) => { setError(''); setMessage(''); setProgress(null); preview.load(file); }} onError={setError} />
        {preview.pendingFile && <div className="parse-progress" role="status" aria-live="polite">
          <label>Parsing {preview.pendingFile.name} · {Math.floor(preview.bytes / preview.pendingFile.size * 100)}%
            <progress value={preview.bytes} max={preview.pendingFile.size} />
          </label>
          <button className="secondary" onClick={preview.cancel}>Cancel parsing</button>
        </div>}
        {loaded && <div className="file-summary">
          <p><strong>{loaded.file.name}</strong> · {(loaded.file.size / 1024 / 1024).toFixed(2)} MB · {result?.totalLines.toLocaleString()} lines · <strong>Local, not automatically uploaded</strong></p>
          <div className="actions">
            <button className="primary" disabled={!saveAllowed} onClick={() => void handleSave()}>{busy ? 'Saving…' : 'Save to Fabric'}</button>
            <button className="secondary" disabled={busy} onClick={() => { preview.clear(); setLocalView(true); setMessage(''); setError(''); setProgress(null); }}>Clear preview</button>
          </div>
          {!connected && <p className="muted">Preview works without sign-in. Configure Rayfin and sign in to enable saving; explicit offline mode never saves.</p>}
          {!!result?.errorCount && <p className="error">Save blocked: {result.errorCount.toLocaleString()} invalid lines. Fix the source file and select it again.</p>}
          <p className="muted tiny">Saving uses grouped checks and bounded, retry-safe serial writes, not bulk ingestion. Original lines are preserved; the 100 MB preview limit does not imply fast uploads.</p>
        </div>}
        {progress && <p aria-live="polite">{progress.completed.toLocaleString()} / {progress.total.toLocaleString()} lines processed</p>}
        {message && <p className="success" role="status">{message}</p>}
        {preview.notice && <p role="status">{preview.notice}</p>}
        {preview.error && <p className="error" role="alert">{preview.error} Previous loaded preview, if any, is unchanged.</p>}
        {error && <p className="error" role="alert">{error}</p>}
        {!!result?.errorCount && <details className="diagnostics">
          <summary>{result.errorCount.toLocaleString()} invalid lines in {result.fileName} · showing {result.errors.length}</summary>
          <ol>{result.errors.map((item) => <li key={item.lineNumber}>Line {item.lineNumber}: {item.reason}</li>)}</ol>
          {result.errorCount > result.errors.length && <p>Only the first 100 diagnostics are retained; the total includes every invalid line.</p>}
        </details>}
      </section>

      <nav className="actions view-switch" aria-label="Data source">
        <button className="secondary" aria-pressed={localView} onClick={() => setLocalView(true)}>Local file preview</button>
        <button className="secondary" aria-pressed={!localView} disabled={!connected} onClick={() => setLocalView(false)}>Stored Fabric records</button>
      </nav>
      {localView && result && <section className="card">
        <h2>Log summary</h2>
        <p>{result.validLines.toLocaleString()} valid events · {result.errorCount.toLocaleString()} invalid lines</p>
        <p className="muted">Event time range: {result.firstTimestamp ?? 'Unavailable'} — {result.lastTimestamp ?? 'Unavailable'} (source log time; no timezone supplied)</p>
        <dl className="severity-summary">{SEVERITIES.map((severity) => <div key={severity}><dt>{severity}</dt><dd>{result.severityCounts[severity].toLocaleString()}</dd></div>)}</dl>
      </section>}

      <div className="content-grid">
        <section className="card">
          <h2>Equipment</h2>
          {localView
            ? result?.machineId && result.siteId
              ? <div className="device-button selected"><strong>{result.machineId}</strong><span>{result.siteId} · {result.month}</span><small>Detected from local log records; not a stored upload</small></div>
              : <p className="empty">{result?.identityConflict ? 'Conflicting equipment identifiers. No single device can be attributed to this file.' : 'Drop a log to detect equipment and site.'}</p>
            : devices.length === 0 ? <p className="empty">No uploaded equipment records yet.</p>
              : <ul className="device-list">{devices.map((device) => <li key={device.machine_id}>
                <button className={`device-button ${selectedMachine === device.machine_id ? 'selected' : ''}`} onClick={() => setSelectedMachine(device.machine_id)}>
                  <strong>{device.machine_id}</strong><span>{device.site_id} · {device.uploads} uploads</span><small>Last upload {formatDate(device.last_upload)}</small>
                </button>
              </li>)}</ul>}
          {!localView && <button className="secondary" onClick={() => void loadOverview().catch((cause: unknown) => setError(String(cause)))}>Refresh equipment</button>}
        </section>
        <section className="card">
          <h2>Maintenance recommendations</h2>
          {localView ? <p className="empty">A local log preview does not run the predictive-maintenance model. No probability or recommendation is generated.</p>
            : prediction ? <div className="recommendation">
              <strong>{prediction.preventive_maintenance_recommended === 1 ? 'Maintenance recommended' : 'No maintenance flag'}</strong>
              <span>{(prediction.preventive_maintenance_probability_14d * 100).toFixed(1)}% model probability · 14 days</span>
              <small>As of {prediction.prediction_timestamp} · decision support only</small>
              <small>Model {prediction.model_version} · scored {formatDate(prediction.scoring_timestamp)}</small>
            </div> : <p className="empty">No Lakehouse prediction is available. Recommendations appear only after a scheduled-model result is connected.</p>}
          <p className="muted tiny">Predictions are read-only Lakehouse data; the app never invents operational values.</p>
        </section>
      </div>
      <section className="card">
        <div className="section-heading">
          <div><h2>Event history</h2><p className="muted">{localView ? result?.machineId ?? 'Local file' : selectedMachine || 'Select equipment'}</p></div>
          {!localView && selectedMachine && <button className="secondary" onClick={() => void loadEvents(selectedMachine).catch((cause: unknown) => setError(String(cause)))}>Refresh events</button>}
        </div>
        {visibleEvents.length === 0 ? <p className="empty">No valid log lines to display.</p>
          : <ol className="event-list">{visibleEvents.map((event) => <li key={event.key}>
            <div className="event-meta"><span>{event.time} {event.severity}</span><span>{event.file} · line {event.line}</span></div>
            <code>{event.raw}</code>
          </li>)}</ol>}
        <p className="muted tiny">{localView ? 'Showing up to 100 newest valid events by log timestamp. Summary counts cover the whole file.' : 'Showing up to 100 latest matching stored rows.'} Raw log lines are displayed unchanged.</p>
      </section>
    </main>
  );
}
