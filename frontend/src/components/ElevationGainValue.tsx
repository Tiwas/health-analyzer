import type { CSSProperties } from 'react';
import { useI18n } from '../i18n';

type ElevationGainVariant = 'table' | 'kpi';

const RAW_TAG_STYLE: Record<ElevationGainVariant, CSSProperties> = {
  table: { fontSize: 10.5, color: 'var(--muted)', marginLeft: 4 },
  kpi: { fontSize: 11.5, color: 'var(--muted)', fontWeight: 400, marginLeft: 5 },
};

interface ElevationGainValueProps {
  correctedGainM: number | null | undefined;
  rawGainM: number | null | undefined;
  variant?: ElevationGainVariant;
}

export function ElevationGainValue({
  correctedGainM,
  rawGainM,
  variant = 'table',
}: ElevationGainValueProps) {
  const { t } = useI18n();
  if (correctedGainM != null) {
    return (
      <>
        +{Math.round(correctedGainM)} {t.common.meterUnit}
      </>
    );
  }
  if (rawGainM != null) {
    return (
      <>
        +{Math.round(rawGainM)} {t.common.meterUnit}
        <span style={RAW_TAG_STYLE[variant]}>({t.route3d.rawPrefix})</span>
      </>
    );
  }
  return <>–</>;
}
