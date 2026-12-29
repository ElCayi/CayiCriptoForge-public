// Los marcos del panel y lo que dura cada vela. Sin nada más, para que las pruebas de node puedan
// importarlo (api.ts no se puede: su clase ApiError no es solo tipos).

/**
 * Los marcos del panel, de menor a mayor: Alt+, y Alt+. van por este orden. 1w, de lunes a
 * lunes (00:00 UTC), la agrega la API con las velas de 1d (chart.py).
 */
export const TIMEFRAMES = ['1m', '5m', '15m', '30m', '1h', '4h', '1d', '1w'] as const
export type Timeframe = (typeof TIMEFRAMES)[number]

/** Lo que dura una vela de `tf`, en segundos. */
export function tfSeconds(tf: Timeframe): number {
  const unit = { m: 60, h: 3600, d: 86400, w: 7 * 86400 }[tf.slice(-1) as 'm' | 'h' | 'd' | 'w']
  return Number(tf.slice(0, -1)) * unit
}
