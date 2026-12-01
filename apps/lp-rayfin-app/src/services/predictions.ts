import type { VersionedPredictionRecord } from '../contracts';

export interface ReadOnlyLakehousePredictionSource {
  readonly connectorType: 'fabric-sqlanalytics';
  readonly readOnly: true;
  readLatestForMachine(machineId: string): Promise<VersionedPredictionRecord | null>;
}

export type PredictionResult =
  | { status: 'unconfigured' }
  | { status: 'available'; prediction: VersionedPredictionRecord }
  | { status: 'not-found' };

export class LakehousePredictionReader {
  private source?: ReadOnlyLakehousePredictionSource;

  constructor(source?: ReadOnlyLakehousePredictionSource) {
    this.source = source;
  }

  configure(source: ReadOnlyLakehousePredictionSource): void {
    this.source = source;
  }

  async latestForMachine(machineId: string): Promise<PredictionResult> {
    if (!this.source) {
      return { status: 'unconfigured' };
    }

    const prediction = await this.source.readLatestForMachine(machineId);
    if (!prediction) {
      return { status: 'not-found' };
    }

    if (prediction.machine_id !== machineId
      || !Number.isFinite(prediction.preventive_maintenance_probability_14d)
      || prediction.preventive_maintenance_probability_14d < 0
      || prediction.preventive_maintenance_probability_14d > 1
      || !/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(prediction.prediction_timestamp)
      || ![0, 1].includes(prediction.preventive_maintenance_recommended)
      || typeof prediction.model_version !== 'string'
      || !prediction.model_version.trim()
      || typeof prediction.scoring_timestamp !== 'string'
      || !Number.isFinite(Date.parse(prediction.scoring_timestamp))) {
      throw new Error('Lakehouse prediction row does not match the versioned prediction contract.');
    }

    return { status: 'available', prediction };
  }
}

export const lakehousePredictionReader = new LakehousePredictionReader();

export function bindLakehousePredictions(
  query: (machineId: string) => Promise<VersionedPredictionRecord | null>,
): void {
  lakehousePredictionReader.configure({
    connectorType: 'fabric-sqlanalytics',
    readOnly: true,
    readLatestForMachine: query,
  });
}
