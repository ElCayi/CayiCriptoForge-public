# CayiCriptoForge

Plataforma de investigación, simulación y evaluación de estrategias de trading sobre futuros perpetuos de Bitcoin en
[Hyperliquid](https://hyperliquid.xyz).

**Python · Rust · TypeScript · FastAPI · [NautilusTrader](https://nautilustrader.io) · Nix**

- **Simulador** de Hyperliquid: comisiones, funding, margen y liquidaciones según sus reglas publicadas, con el
  margen contrastado con datos públicos del exchange.
- **Evaluación estadística:** registro reproducible de todos los experimentos y Deflated Sharpe Ratio contra el sobreajuste.
- **Panel web** interactivo: gráficos, indicadores, herramientas de dibujo y análisis de cada backtest.
- **Datos y alertas:** ingesta verificada, grabadores de mercado y avisos por Telegram y correo.

*Research platform for BTC perpetual futures: exchange simulator, experiment registry, web panel, data recorders and alerts.*

![El gráfico ampliado, con dibujos y la caja de una operación larga](images/grafico-maximizado.png)

*El gráfico ampliado, con dibujos y la caja de una operación larga, con su precio de liquidación.*

![El panel entero, con el cruce de medias de ejemplo](images/panel.png)

*Un cruce de medias de ejemplo: pierde el 89,51 %, y el panel lo enseña tal cual.*

## Mi papel y cómo se desarrolla

La dirección es mía: defino el producto, los requisitos, las prioridades y los criterios de calidad, y decido entre las
alternativas técnicas.

El código lo escriben agentes de Claude Code, que coordino en **sesiones paralelas de tmux**:

- **Un Git worktree por línea de trabajo** (simulador, panel, infraestructura), para que nadie pise a nadie.
- **Un agente coordinador** reparte el trabajo, revisa los cambios y los integra.
- **Papeles separados:** por norma, uno construye, otro pule y otro revisa intentando romperlo.
- **Una sola entrada:** lint, tipos y tests en verde antes de fusionar, con historial lineal.
- **Todo en un sandbox,** y cada push lo autorizo yo con una llave física.

## El problema que resuelve

Al probar muchas variantes de una estrategia, alguna sale bien por azar: es el sobreajuste. Para que eso no se confunda con
una ventaja real:

1. **Todo experimento queda registrado** y nada se borra; cada línea lleva el hash de la anterior.
2. **El listón sube con el número de variantes probadas**
   ([Deflated Sharpe Ratio](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2460551)).
3. **La estrategia que lo pasa se congela**, se sella con la hora de un tercero y se evalúa con datos posteriores.

## Arquitectura

```mermaid
flowchart LR
  A["Datos públicos<br/>Binance · Hyperliquid"] --> B["Datos<br/>verificados"]
  R["Grabadores"] --> B
  B --> C["Simulador"] --> D["Registro<br/>y evaluación"] --> E["Congelar y evaluar<br/>con datos nuevos"]
  B --> P["Panel web"]
  D --> P
  B --> L["Alarmas"]
```

| Dónde | Qué |
|---|---|
| `src/cayiforge/data/` | la ingesta: contrasta las velas de Binance con otras series suyas y, si algo no cuadra y no lo puede aclarar, se detiene y deja un informe con las opciones |
| `src/cayiforge/backtest/` | comisiones, funding, margen, liquidaciones, stops y take profits de Hyperliquid; el registro de experimentos, la evaluación estadística y la prueba con datos posteriores |
| `src/cayiforge/strategies/` | tres estrategias de ejemplo |
| `src/cayiforge/panel/`, `web/` | el panel: FastAPI y TypeScript |
| `src/cayiforge/alarms/` | las alarmas, con el mismo código sobre el histórico y en vivo |
| `server/` | el grabador de velas y del mark price, en Python; los nuevos y el servicio de avisos, en Rust, sin instalar todavía; y sus servicios de systemd, aislados |

## Probarlo

Con [uv](https://docs.astral.sh/uv/) y, para el panel, node >= 22.18 y [pnpm](https://pnpm.io/) >= 11. Con Nix, `nix develop` lo
trae todo.

Con el repo clonado con git (el zip no vale: el registro se apoya en git):

```sh
uv sync --frozen
# 1. Datos públicos de Hyperliquid: unos 3 MB, un minuto.
uv run --frozen python -m cayiforge.data.ingest --source hyperliquid
# 2. El registro de pruebas, una sola vez.
uv run --frozen python -c 'from cayiforge.backtest import trials
trials.create(confirm="Cayi confirmed that no machine has a trials registry to restore")'
# 3. Un backtest de ejemplo, y el panel en http://127.0.0.1:5173
uv run --frozen python -m cayiforge.backtest run configs/backtest/sma_cross_hyperliquid_1h.toml
./scripts/panel.sh
```

El segundo paso es a mano a propósito: un registro nuevo pone a cero la cuenta de lo ya probado, así que el programa nunca
lo crea solo. En un clon recién hecho no hay nada que perder. El ejemplo es un cruce de medias, para ver la plataforma en
marcha, no una estrategia que gane.

## Los tests

```sh
uv run --frozen pytest -q     # lo que se salta dice por qué
./scripts/check.sh            # todas las comprobaciones: además, lint, tipos, el panel y el Rust (con Nix)
```

## Lo que falta

- **En el simulador:** la liquidación con el mark price (hoy cobra de menos) y el TP/SL ligado a la entrada. Los stops y
  los take profits sueltos ya están, pero los dispara la vela, no el mark.
- **Fuera de él:** instalar las alarmas y los grabadores nuevos, y el bot en vivo.

## Qué es esta copia

Una foto del proyecto, de diciembre de 2026, en un solo commit; el desarrollo sigue en privado. Faltan los documentos internos (los
comentarios citan `docs/…`, `AGENTS.md` y secciones de un README más largo), el registro de pruebas y los datos. Los códigos como
`Pap-2 = b` son decisiones y notas internas, apuntadas en esos documentos. Los servidores llevan nombres inventados (`north` y
`south`). Se publica para leerla: no lleva licencia abierta. Lo que es de otros, en [THIRD_PARTY.md](THIRD_PARTY.md). Nada de esto es
consejo de inversión.
