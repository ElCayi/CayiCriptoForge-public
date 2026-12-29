"""Alarmas: avisos de precio o de indicador al cierre de cada vela, sin operar (docs/alarmas.md).

Cada alarma es un `Actor` de Nautilus (`base.Alarm`) que solo apunta avisos (`alert.Alert`);
`replay.replay` la repite sobre velas cerradas, con el mismo código en el Lab y en vivo.
"""
