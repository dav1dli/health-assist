"""Wellbeing domain: derived stats refresh, reads, manual body measurements (wellbeing.md).

| Module            | Contents                                                              |
|-------------------|-----------------------------------------------------------------------|
| common.py         | method versions, offset parser, source keys, units                    |
| reference.py      | BP thresholds (one table for categories and bands), BMI categories    |
| refresh.py        | the refresh framework (batches, lock, replace by range) and status    |
| sleep.py, weight.py, blood_pressure.py, heart_rate.py, spo2.py | derivation + reads per metric |
| activity.py       | activity reads (primary data)                                         |
| body.py           | manual body measurements and body-composition reads                   |
| series.py         | shared series reads: ranges, buckets, sources, the auto source        |
| views.py          | one-response chart views and the overview part                        |
"""
