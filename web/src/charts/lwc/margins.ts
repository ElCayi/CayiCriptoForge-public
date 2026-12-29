// Los márgenes de las escalas de precios con AUTO: lo que dejan por encima del valor más alto a la
// vista y por debajo del más bajo, en parte del alto del panel. Sin importaciones, para que
// smoke.mjs los lea de aquí.

/** Los del panel principal del precio: pequeños, para que las velas salgan
 *  altas, aunque la leyenda tape alguna. */
export const PRICE_MARGINS = { top: 0.1, bottom: 0.05 }

/** Los de fábrica de la librería (5.2.1): los de la equity y los de los paneles de debajo (los del
 *  volumen, solo arriba). */
export const LIBRARY_MARGINS = { top: 0.2, bottom: 0.1 }

/** Los del panel del volumen: los de fábrica arriba, para su fila de la leyenda, y nada abajo, para
 *  que sus barras salgan del borde del panel, como en Binance y en TradingView. */
export const VOLUME_MARGINS = { top: LIBRARY_MARGINS.top, bottom: 0 }
