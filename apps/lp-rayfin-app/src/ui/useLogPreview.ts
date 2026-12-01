import { useCallback, useEffect, useRef, useState } from 'react';
import { validateLogFile, type PreviewResult } from '../services/logPreview.ts';

type WorkerResponse =
  | { type: 'progress'; bytes: number }
  | { type: 'complete'; result: PreviewResult }
  | { type: 'error'; message: string };

export function useLogPreview(onLoaded: () => void) {
  const worker = useRef<Worker | null>(null);
  const loadedCallback = useRef(onLoaded);
  loadedCallback.current = onLoaded;
  const [loaded, setLoaded] = useState<{ file: File; result: PreviewResult } | null>(null);
  const [pendingFile, setPendingFile] = useState<File | null>(null);
  const [bytes, setBytes] = useState(0);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  const stop = useCallback(() => {
    worker.current?.terminate();
    worker.current = null;
    setPendingFile(null);
  }, []);
  useEffect(() => () => worker.current?.terminate(), []);

  const load = useCallback((file: File) => {
    stop();
    setError('');
    setNotice('');
    setBytes(0);
    try {
      validateLogFile(file);
      const current = new Worker(new URL('../services/logPreview.worker.ts', import.meta.url), { type: 'module' });
      worker.current = current;
      setPendingFile(file);
      current.onmessage = (event: MessageEvent<WorkerResponse>) => {
        if (worker.current !== current) return;
        if (event.data.type === 'progress') setBytes(event.data.bytes);
        else {
          if (event.data.type === 'complete') {
            setLoaded({ file, result: event.data.result });
            loadedCallback.current();
          } else setError(event.data.message);
          stop();
        }
      };
      current.onerror = (event) => {
        if (worker.current !== current) return;
        event.preventDefault();
        setError(`Log preview failed: ${event.message || 'background parser unavailable'}`);
        stop();
      };
      current.postMessage(file);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
      stop();
    }
  }, [stop]);

  const cancel = useCallback(() => {
    stop();
    setNotice('Parsing cancelled. The previous loaded preview, if any, is unchanged.');
  }, [stop]);
  const clear = useCallback(() => {
    stop();
    setLoaded(null);
    setError('');
    setNotice('');
    setBytes(0);
  }, [stop]);
  return { loaded, pendingFile, bytes, error, notice, load, cancel, clear };
}
