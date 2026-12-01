import { LogRecord } from './LogRecord.js';
import { LogUpload } from './LogUpload.js';

export type AppSchema = {
  LogUpload: LogUpload;
  LogRecord: LogRecord;
};

export const schema = [LogUpload, LogRecord];
