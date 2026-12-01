import {
  authenticated,
  date,
  entity,
  int,
  text,
  uuid,
} from '@microsoft/rayfin-core';

@entity()
@authenticated(['create', 'read'])
export class LogRecord {
  @uuid()
  id!: string;

  @text({ max: 64, unique: true })
  record_key!: string;

  @text({ max: 64 })
  upload_id!: string;

  @text({ max: 64 })
  machine_id!: string;

  @text({ max: 32 })
  site_id!: string;

  @text({ max: 32 })
  source_file!: string;

  @int()
  line_number!: number;

  @text({ max: 4000 })
  raw_line!: string;

  @date()
  uploaded_at!: Date;
}
