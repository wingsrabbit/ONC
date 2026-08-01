// Agent/SQLite 的 legacy net_in/net_out 是 MiB/s（bytes/s ÷ 1024²）。
// 网络界面使用 SI bit rate：1 MiB/s = 8.388608 Mbps。
export const MIB_PER_SECOND_TO_MBPS = (8 * 1024 * 1024) / 1_000_000;

export function mibPerSecondToMbps(value) {
  const n = Number(value);
  return Number.isFinite(n) ? Math.max(0, n) * MIB_PER_SECOND_TO_MBPS : 0;
}

/** 返回将 legacy MiB/s 直接缩放到合适 SI bit-rate 单位的系数。 */
export function trafficDisplayUnit(values) {
  const peakMbps = Math.max(0, ...(values || []).map(mibPerSecondToMbps));
  if (peakMbps >= 1000) return { unit: "Gbps", scale: MIB_PER_SECOND_TO_MBPS / 1000 };
  if (peakMbps >= 1) return { unit: "Mbps", scale: MIB_PER_SECOND_TO_MBPS };
  if (peakMbps >= 0.001) return { unit: "Kbps", scale: MIB_PER_SECOND_TO_MBPS * 1000 };
  return { unit: "bps", scale: MIB_PER_SECOND_TO_MBPS * 1_000_000 };
}

export function formatTrafficRate(value) {
  if (value === null || value === undefined || value === "" || !Number.isFinite(Number(value))) return "—";
  const stored = Math.max(0, Number(value));
  const { unit, scale } = trafficDisplayUnit([stored]);
  const displayed = stored * scale;
  if (unit === "bps") return `${Math.round(displayed)} ${unit}`;
  if (unit === "Kbps") return `${displayed.toFixed(1)} ${unit}`;
  return `${displayed.toFixed(2)} ${unit}`;
}
