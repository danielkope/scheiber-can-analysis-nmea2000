# 12.5 Mapping register — Guess

| **CAN ID** | **Bytes** | **Signal**                        | **Type / endian** | **Scale / unit**                              | **Confidence** | **Interpretation**                                 |
|------------|-----------|-----------------------------------|-------------------|-----------------------------------------------|----------------|----------------------------------------------------|
The former guess that primary bytes 4-5 might be SoC or Fahrenheit temperature
was superseded by live validation on 2026-08-28. The field is Celsius
temperature encoded as `uint16LE - 40`, and SoC is carried by the six adjacent
companion frames. See `docs/SCHEIBER_BATTERY_TELEMETRY.md`.
