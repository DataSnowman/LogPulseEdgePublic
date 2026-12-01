import { inspectLogFile } from './logPreview.ts';

self.onmessage = async (event: MessageEvent<File>) => {
  try {
    const result = await inspectLogFile(event.data, (bytes) => {
      self.postMessage({ type: 'progress', bytes });
    });
    self.postMessage({ type: 'complete', result });
  } catch (cause) {
    self.postMessage({ type: 'error', message: cause instanceof Error ? cause.message : String(cause) });
  }
};
