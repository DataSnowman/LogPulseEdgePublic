import {
  authenticated,
  date,
  entity,
  int,
  text,
  uuid,
} from '@microsoft/rayfin-core';

@entity()
@authenticated(['create', 'read', 'update'])
export class LogUpload {
  @uuid()
  id!: string;

  @text({ max: 64, unique: true })
  idempotency_key!: string;

  @text({ max: 64 })
  file_sha256!: string;

  @text({ max: 32 })
  source_system!: string;

  @text({ max: 32 })
  site_id!: string;

  @text({ max: 64 })
  machine_id!: string;

  @text({ max: 32 })
  file_name!: string;

  @text({ max: 7 })
  month!: string;

  @int()
  line_count!: number;

  @text({ max: 16 })
  state!: string;

  @date()
  uploaded_at!: Date;
}
