"""Dados de exemplo e geradores de arquivos para os testes."""

from __future__ import annotations

from io import BytesIO, StringIO

import pandas as pd

SAKI_SPI_CSV = """Board_Barcode,Component,Pad_No,Volume_Pct,Height_um,Area_Pct,Offset_X_um,Offset_Y_um,Job_Name,Line_Name,Inspection_Time,Lane
PNL-001,R1,1,98.0,120,101,5,5,JOB-A,SMT-01,2026-11-30 08:00:00,1
PNL-001,R1,2,42.0,110,90,3,4,JOB-A,SMT-01,2026-11-30 08:00:00,1
PNL-001,C1,1,100.0,121,100,1,1,JOB-A,SMT-01,2026-11-30 08:00:00,1
PNL-001,C1,2,162.0,125,140,1,1,JOB-A,SMT-01,2026-11-30 08:00:00,1
PNL-002,U1,1,101.0,60,100,1,1,JOB-A,SMT-01,2026-11-30 08:05:00,1
PNL-002,D1,1,100.0,120,100,1,1,JOB-A,SMT-01,2026-11-30 08:05:00,1
PNL-002,D1,2,99.0,120,100,1,1,JOB-A,SMT-01,2026-11-30 08:05:00,1
PNL-003,Q1,1,100.0,120,100,1,1,JOB-A,SMT-01,2026-11-30 08:10:00,1
"""

KOHYOUNG_AOI_CSV = """Panel_Barcode,CRD,Part_Name,Package_Type,Defect_Type,Shift_X_um,Shift_Y_um,Judgment,Inspection_Time,Job_Name,Line_Name
PNL-001,R1,RES-10K,0402,Missing,,,NG,2026-11-30 08:01:00,JOB-A,SMT-01
PNL-001,C1,CAP-1uF,0603,Bridge,,,NG,2026-11-30 08:01:00,JOB-A,SMT-01
PNL-002,U1,MCU,QFN32,Insufficient_Solder,,,NG,2026-11-30 08:06:00,JOB-A,SMT-01
PNL-002,D1,DIODE,SOD123,Polarity,,,NG,2026-11-30 08:06:00,JOB-A,SMT-01
PNL-002,D1,DIODE,SOD123,Shift,150,10,False Call,2026-11-30 08:06:00,JOB-A,SMT-01
PNL-003,Q1,MOSFET,SOT23,Tombstone,,,False Call,2026-11-30 08:11:00,JOB-A,SMT-01
PNL-009,X1,CONN,THT,Tombstone,,,NG,2026-11-30 08:12:00,JOB-A,SMT-01
"""


def make_recipe_xlsx(job_name: str = "JOB-A", rows: list[dict] | None = None) -> BytesIO:
    """Gera uma planilha no layout de cobertura Koh Young (A2 = Job Name, cabeçalho na linha 4)."""
    rows = rows if rows is not None else [
        {"Inspection Type": "body", "CRD": "R1", "Part Name": "RES-10K", "Package Type": "0402",
         "Pad Count": 2, "Use_Polarity": "N"},
        {"Inspection Type": "body", "CRD": "D1", "Part Name": "DIODE", "Package Type": "SOD123",
         "Pad Count": 2, "Use_Polarity": "Y"},
        {"Inspection Type": "lead", "CRD": "D1", "Part Name": "DIODE", "Package Type": "SOD123",
         "Pad Count": 2, "Use_Polarity": "Y"},
        {"Inspection Type": "BODY", "CRD": "U1", "Part Name": "MCU", "Package Type": "QFN32",
         "Pad Count": 33, "Use_Polarity": "Yes"},
    ]
    buffer = BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        pd.DataFrame([["Coverage Report"], [f"Job Name: {job_name}"], [None]]).to_excel(
            writer, index=False, header=False, startrow=0
        )
        pd.DataFrame(rows).to_excel(writer, index=False, startrow=3)
    buffer.seek(0)
    buffer.name = "coverage.xlsx"  # type: ignore[attr-defined]
    return buffer


def to_xlsx(csv_text: str, name: str) -> BytesIO:
    buffer = BytesIO()
    pd.read_csv(StringIO(csv_text), dtype=str).to_excel(buffer, index=False, engine="openpyxl")
    buffer.seek(0)
    buffer.name = name  # type: ignore[attr-defined]
    return buffer
