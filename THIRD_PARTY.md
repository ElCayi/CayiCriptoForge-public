# De otros

Esta copia no lleva librerías: las baja quien la instala, cada una con su licencia. Las principales:

| Qué | Para qué | Licencia |
|---|---|---|
| [NautilusTrader](https://github.com/nautechsystems/nautilus_trader) | el motor de backtest y de live | LGPL-3.0-or-later |
| [Lightweight Charts](https://github.com/tradingview/lightweight-charts) (TradingView) | los gráficos del panel | Apache-2.0 |
| [lightweight-charts-drawing](https://www.npmjs.com/package/lightweight-charts-drawing) | los dibujos | MIT |
| [dockview](https://github.com/mathuo/dockview) | las ventanas del panel | MIT |
| [pandas](https://pandas.pydata.org/), [uvicorn](https://www.uvicorn.org/) | tablas y servidor | BSD-3-Clause |
| [PyArrow](https://arrow.apache.org/) | los Parquet | Apache-2.0 |
| [FastAPI](https://fastapi.tiangolo.com/), [Plotly](https://plotly.com/python/) | la API y los informes | MIT |

**Lo que sí va copiado aquí:**

- Trazados de iconos de [Material Symbols](https://github.com/google/material-design-icons) (Google), en
  `web/src/style.css` y `web/src/drawing/icons.ts`, con licencia Apache-2.0 ([su texto](licenses/Apache-2.0.txt)).
  Se han cambiado: solo se usa el trazado, con otro tamaño y otro color.
- Dos cálculos de [Lightweight Charts](https://github.com/tradingview/lightweight-charts) 5.2.1 (TradingView, Apache-2.0:
  [su texto](licenses/Apache-2.0.txt)), reescritos en `web/src/charts/lwc/candlebox.ts`: el ancho de una vela y el suavizado con que
  junta varias.
- Los certificados raíz de DigiCert y Sectigo que sellan la hora (`src/cayiforge/backtest/tsa_roots/`): son
  públicos.

**El logo** es de Cayi, hecho con ayuda de ChatGPT.

**Los datos:** ninguno, salvo unas pocas filas de muestra en los tests. La historia de precios se baja de [Binance](https://data.binance.vision) y de la API pública
de Hyperliquid. Algunas medidas que citan los comentarios salen de los fills públicos de
[Hydromancer](https://huggingface.co/datasets/Hydromancer/hyperliquid-reservoir), CC-BY-4.0, y otras, de los archivos gratuitos
de [Tardis](https://tardis.dev). Los lectores de Tardis y de CryptoHFTData están, y sus datos no, porque no se pueden
redistribuir.
