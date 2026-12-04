# Generator state RTR test, 2026-12-04

Question: does the Scheiber generator controller answer a remote request (RTR)
for its change-only state frame `0x02440B88`? If so, the bridge can learn the
generator state after a restart even when the House selector is on Shore/OFF.

Conditions: generator off (settled), House and A/C panels on Shore, bridge
5.12.1 running on the Cerbo, NMEA 2000 network on.

Method: `candump -ta can0` on the Cerbo while sending two payload-free
extended RTRs about 3 s apart (`cansend can0 02440B88#R`, DLC 0, the same
form the bridge uses for the panel source queries `02400B88`/`02400B90`).

Result (`scheiber_generator_rtr_20261204T193621Z.can0.txt`, 1403 frames):

| request (epoch s)  | reply             | delay  |
|--------------------|-------------------|--------|
| 1796412983.867867  | `02440B88 [1] 00` | 1.0 ms |
| 1796412987.039863  | `02440B88 [1] 00` | 2.0 ms |

No other frame from node `0B88` changed; the heartbeat `00000B88`, `02060B88`
and `02040B88` frames continued as before. The bridge logged
`RX generator state 02440B88#00` for each reply and stayed `OFF_IDLE`. The
bridge's own 60 s panel query (`02400B88`/`02400B90`, answered `02`) is also
in the capture.

Still open: the reply while the generator runs (expected `01`), ideally with
the House on Shore.
