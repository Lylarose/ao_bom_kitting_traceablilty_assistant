"""
AI-Powered AO/BOM Kitting & Traceability Assistant
-------------------------------------------------



What it does:
- Creates AO-based kitting jobs
- Imports a BOM from PDF text extraction when PyMuPDF is installed
- Allows manual BOM entry/import when OCR/PDF extraction is imperfect
- Calculates required quantities using:
      total required = ceil((placements * build_qty * 1.05) + 510)
- Lets an operator scan or type part numbers to verify kit completeness
- Stores jobs, BOM lines, scans, and audit history in SQLite
- Provides a "Previous AOs" tab for traceability review
- Includes a "Required Quantity Calculator" tab for quick standalone calculations

Optional dependency:
    pip install pymupdf

This app intentionally avoids requiring paid APIs so it can run as a local prototype.
If you want true OCR for scanned PDFs, add PaddleOCR or Tesseract later.
"""

import csv
import math
import os
import re
import sqlite3
import sys
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

APP_TITLE = "AI AO/BOM Kitting & Traceability Assistant"
DB_NAME = "ao_bom_traceability.db"

# -----------------------------
# Database Layer
# -----------------------------

class TraceabilityDB:
    def __init__(self, db_path=DB_NAME):
        self.db_path = db_path
        self.conn = sqlite3.connect(self.db_path)
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self.create_tables()

    def create_tables(self):
        cur = self.conn.cursor()

        cur.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ao_number TEXT NOT NULL UNIQUE,
                build_qty INTEGER NOT NULL,
                bom_file TEXT,
                created_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'Active',
                notes TEXT
            );
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS bom_lines (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL,
                part_number TEXT NOT NULL,
                placement_qty INTEGER NOT NULL,
                total_required INTEGER NOT NULL,
                scanned_qty INTEGER NOT NULL DEFAULT 0,
                is_complete INTEGER NOT NULL DEFAULT 0,
                source_line TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
            );
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS scans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL,
                bom_line_id INTEGER,
                scanned_value TEXT NOT NULL,
                scan_result TEXT NOT NULL,
                scanned_at TEXT NOT NULL,
                FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE,
                FOREIGN KEY(bom_line_id) REFERENCES bom_lines(id) ON DELETE SET NULL
            );
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER,
                action TEXT NOT NULL,
                details TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE SET NULL
            );
        """)

        self.conn.commit()

    def create_job(self, ao_number, build_qty, bom_file=None, notes=None):
        now = datetime.now().isoformat(timespec="seconds")
        cur = self.conn.cursor()
        cur.execute("""
            INSERT INTO jobs (ao_number, build_qty, bom_file, created_at, notes)
            VALUES (?, ?, ?, ?, ?);
        """, (ao_number.strip(), int(build_qty), bom_file, now, notes))
        self.conn.commit()
        job_id = cur.lastrowid
        self.log(job_id, "JOB_CREATED", f"AO {ao_number} created with build qty {build_qty}")
        return job_id

    def get_job_by_ao(self, ao_number):
        cur = self.conn.cursor()
        cur.execute("SELECT * FROM jobs WHERE ao_number = ?;", (ao_number.strip(),))
        return cur.fetchone()

    def get_job_by_id(self, job_id):
        cur = self.conn.cursor()
        cur.execute("SELECT * FROM jobs WHERE id = ?;", (job_id,))
        return cur.fetchone()

    def list_jobs(self):
        cur = self.conn.cursor()
        cur.execute("""
            SELECT id, ao_number, build_qty, status, created_at, bom_file
            FROM jobs
            ORDER BY datetime(created_at) DESC;
        """)
        return cur.fetchall()

    def add_bom_line(self, job_id, part_number, placement_qty, total_required, source_line=None):
        now = datetime.now().isoformat(timespec="seconds")
        cur = self.conn.cursor()
        cur.execute("""
            INSERT INTO bom_lines
                (job_id, part_number, placement_qty, total_required, source_line, created_at)
            VALUES (?, ?, ?, ?, ?, ?);
        """, (
            job_id,
            normalize_part(part_number),
            int(placement_qty),
            int(total_required),
            source_line,
            now
        ))
        self.conn.commit()

    def replace_bom_lines(self, job_id, lines):
        cur = self.conn.cursor()
        cur.execute("DELETE FROM bom_lines WHERE job_id = ?;", (job_id,))
        self.conn.commit()

        for line in lines:
            self.add_bom_line(
                job_id=job_id,
                part_number=line["part_number"],
                placement_qty=line["placement_qty"],
                total_required=line["total_required"],
                source_line=line.get("source_line")
            )

        self.log(job_id, "BOM_LINES_REPLACED", f"{len(lines)} BOM lines saved")

    def get_bom_lines(self, job_id):
        cur = self.conn.cursor()
        cur.execute("""
            SELECT id, part_number, placement_qty, total_required, scanned_qty, is_complete, source_line
            FROM bom_lines
            WHERE job_id = ?
            ORDER BY part_number;
        """, (job_id,))
        return cur.fetchall()

    def find_bom_line(self, job_id, scanned_value):
        part = normalize_part(scanned_value)
        cur = self.conn.cursor()

        # Exact match first
        cur.execute("""
            SELECT id, part_number, placement_qty, total_required, scanned_qty, is_complete
            FROM bom_lines
            WHERE job_id = ? AND part_number = ?;
        """, (job_id, part))
        row = cur.fetchone()
        if row:
            return row

        # Fuzzy containment fallback for imperfect labels/scans
        cur.execute("""
            SELECT id, part_number, placement_qty, total_required, scanned_qty, is_complete
            FROM bom_lines
            WHERE job_id = ?;
        """, (job_id,))
        for row in cur.fetchall():
            if part and (part in row[1] or row[1] in part):
                return row

        return None

    def record_scan(self, job_id, scanned_value):
        now = datetime.now().isoformat(timespec="seconds")
        scanned_value_norm = normalize_part(scanned_value)
        bom_line = self.find_bom_line(job_id, scanned_value_norm)
        cur = self.conn.cursor()

        if not bom_line:
            cur.execute("""
                INSERT INTO scans (job_id, bom_line_id, scanned_value, scan_result, scanned_at)
                VALUES (?, NULL, ?, ?, ?);
            """, (job_id, scanned_value_norm, "NOT_FOUND", now))
            self.conn.commit()
            self.log(job_id, "SCAN_NOT_FOUND", f"Scanned value not found: {scanned_value_norm}")
            return {
                "result": "NOT_FOUND",
                "message": f"{scanned_value_norm} was not found in this AO BOM."
            }

        bom_line_id, part_number, placement_qty, total_required, scanned_qty, is_complete = bom_line

        if is_complete:
            cur.execute("""
                INSERT INTO scans (job_id, bom_line_id, scanned_value, scan_result, scanned_at)
                VALUES (?, ?, ?, ?, ?);
            """, (job_id, bom_line_id, scanned_value_norm, "ALREADY_COMPLETE", now))
            self.conn.commit()
            self.log(job_id, "SCAN_ALREADY_COMPLETE", f"{part_number} already complete")
            return {
                "result": "ALREADY_COMPLETE",
                "message": f"{part_number} is already complete."
            }

        new_scanned_qty = scanned_qty + 1
        complete = 1 if new_scanned_qty >= total_required else 0

        cur.execute("""
            UPDATE bom_lines
            SET scanned_qty = ?, is_complete = ?
            WHERE id = ?;
        """, (new_scanned_qty, complete, bom_line_id))

        cur.execute("""
            INSERT INTO scans (job_id, bom_line_id, scanned_value, scan_result, scanned_at)
            VALUES (?, ?, ?, ?, ?);
        """, (
            job_id,
            bom_line_id,
            scanned_value_norm,
            "MATCH_COMPLETE" if complete else "MATCH_PARTIAL",
            now
        ))

        self.conn.commit()
        self.log(job_id, "SCAN_MATCH", f"{part_number}: {new_scanned_qty}/{total_required}")

        return {
            "result": "MATCH_COMPLETE" if complete else "MATCH_PARTIAL",
            "message": f"{part_number}: scanned {new_scanned_qty} of {total_required}."
        }

    def mark_job_complete_if_ready(self, job_id):
        lines = self.get_bom_lines(job_id)
        if lines and all(row[5] == 1 for row in lines):
            cur = self.conn.cursor()
            cur.execute("UPDATE jobs SET status = 'Complete' WHERE id = ?;", (job_id,))
            self.conn.commit()
            self.log(job_id, "JOB_COMPLETED", "All BOM lines completed")
            return True
        return False

    def get_scans(self, job_id):
        cur = self.conn.cursor()
        cur.execute("""
            SELECT s.scanned_value, s.scan_result, s.scanned_at, b.part_number
            FROM scans s
            LEFT JOIN bom_lines b ON s.bom_line_id = b.id
            WHERE s.job_id = ?
            ORDER BY datetime(s.scanned_at) DESC;
        """, (job_id,))
        return cur.fetchall()

    def log(self, job_id, action, details=None):
        now = datetime.now().isoformat(timespec="seconds")
        cur = self.conn.cursor()
        cur.execute("""
            INSERT INTO audit_log (job_id, action, details, created_at)
            VALUES (?, ?, ?, ?);
        """, (job_id, action, details, now))
        self.conn.commit()


# -----------------------------
# BOM Parsing / Calculation Logic
# -----------------------------

def normalize_part(value):
    if value is None:
        return ""
    return re.sub(r"[^A-Za-z0-9._\-]", "", str(value).strip()).upper()


def calculate_required_qty(placement_qty, build_qty):
    """
    Standard prototype kitting formula:
        placements * build qty + 5% overage + 510

    Rounded up to the nearest whole unit.
    """
    return int(math.ceil((int(placement_qty) * int(build_qty) * 1.05) + 510))


def extract_text_from_pdf(pdf_path):
    """
    Attempts to extract embedded PDF text using PyMuPDF.
    This works well for digital PDFs.
    For true scanned PDFs, OCR would be needed.
    """
    try:
        import fitz  # PyMuPDF
    except ImportError:
        raise RuntimeError(
            "PyMuPDF is not installed. Install it with: pip install pymupdf\n"
            "You can still use manual BOM entry without PyMuPDF."
        )

    text_chunks = []
    doc = fitz.open(pdf_path)
    for page in doc:
        text_chunks.append(page.get_text())
    return "\n".join(text_chunks)


def parse_bom_text(raw_text, build_qty):
    """
    Parses BOM text by locating a table column labeled Material #.

    Why this version is stronger:
    - It does not guess part numbers from the whole PDF.
    - It looks for the actual BOM table header.
    - It selects part numbers only from the Material # column.
    - It tries to use nearby quantity/placement columns when available.
    - Duplicate Material # values are summed together.

    Expected table headers may include names like:
        Material #
        Material#
        Material Number
        Placement Qty
        Placements
        Qty
        Quantity

    This works best when the PDF has extractable text.
    For scanned image-only PDFs, OCR can be added later.
    """
    parsed = {}
    skipped = []

    lines = [line.rstrip() for line in raw_text.splitlines() if line.strip()]
    if not lines:
        return [], ["No extractable text found in the BOM."]

    material_header_regex = re.compile(r"\bmaterial\s*#?\b|\bmaterial\s+number\b", re.IGNORECASE)
    qty_header_regex = re.compile(
        r"\bplacement\s*qty\b|\bplacements?\b|\bqty\b|\bquantity\b|\bcount\b",
        re.IGNORECASE
    )

    def split_row(line):
        """
        Splits a row while preserving common PDF text extraction patterns.
        Prioritizes tab / multi-space / pipe / comma separated text.
        """
        line = line.strip()
        if "\t" in line:
            return [x.strip() for x in line.split("\t") if x.strip()]
        if "|" in line:
            return [x.strip() for x in line.split("|") if x.strip()]
        if "," in line:
            return [x.strip() for x in line.split(",") if x.strip()]
        # PDFs often preserve columns with 2+ spaces.
        if re.search(r"\s{2,}", line):
            return [x.strip() for x in re.split(r"\s{2,}", line) if x.strip()]
        # Fallback for tightly extracted text.
        return [x.strip() for x in line.split() if x.strip()]

    def find_header_index():
        for i, line in enumerate(lines):
            if material_header_regex.search(line):
                return i
        return None

    def normalize_header(header):
        return re.sub(r"[^a-z0-9#]+", " ", header.lower()).strip()

    header_idx = find_header_index()
    if header_idx is None:
        return [], [
            "Could not find a BOM table header labeled Material #. "
            "Check that the PDF text is extractable or use manual entry."
        ]

    header_cells = split_row(lines[header_idx])
    normalized_headers = [normalize_header(h) for h in header_cells]

    material_col = None
    qty_col = None

    for idx, header in enumerate(normalized_headers):
        if re.search(r"\bmaterial\s*#?\b|\bmaterial\s+number\b", header, re.IGNORECASE):
            material_col = idx
            break

    for idx, header in enumerate(normalized_headers):
        if qty_header_regex.search(header):
            qty_col = idx
            break

    # Fallback: sometimes "Material" and "#" split into adjacent cells.
    if material_col is None:
        for idx in range(len(normalized_headers) - 1):
            if normalized_headers[idx] == "material" and normalized_headers[idx + 1] == "#":
                material_col = idx + 1
                break

    if material_col is None:
        return [], [
            "Found a possible header row, but could not identify the Material # column."
        ]

    # If there is no clear quantity column, use the first reasonable numeric column after Material #.
    data_lines = lines[header_idx + 1:]

    for original_line in data_lines:
        line = original_line.strip()

        # Stop when another major section starts.
        if re.search(r"\bnotes?\b|\brevision\b|\bapproved\b|\bsignature\b", line, re.IGNORECASE):
            continue

        cells = split_row(line)

        # Skip repeated headers.
        if any(material_header_regex.search(cell) for cell in cells):
            continue

        if material_col >= len(cells):
            skipped.append(line)
            continue

        material = normalize_part(cells[material_col])

        if not material:
            skipped.append(line)
            continue

        placement_qty = None

        if qty_col is not None and qty_col < len(cells):
            qty_match = re.search(r"\d+", cells[qty_col])
            if qty_match:
                placement_qty = int(qty_match.group())

        if placement_qty is None:
            # Quantity fallback: use first small positive integer in columns other than Material #.
            # Avoid treating numbers inside Material # as the placement qty.
            qty_candidates = []
            for idx, cell in enumerate(cells):
                if idx == material_col:
                    continue
                for match in re.findall(r"\b\d+\b", cell):
                    value = int(match)
                    if 0 < value < 100000:
                        qty_candidates.append(value)

            if qty_candidates:
                placement_qty = min(qty_candidates)

        if placement_qty is None:
            # If a BOM row has a material but no qty, default to 1 so it can still be reviewed.
            placement_qty = 1

        if material not in parsed:
            parsed[material] = {
                "part_number": material,
                "placement_qty": 0,
                "source_line": original_line
            }

        parsed[material]["placement_qty"] += placement_qty

    result = []
    for part, data in parsed.items():
        total_required = calculate_required_qty(data["placement_qty"], build_qty)
        result.append({
            "part_number": part,
            "placement_qty": data["placement_qty"],
            "total_required": total_required,
            "source_line": data["source_line"]
        })

    result.sort(key=lambda x: x["part_number"])
    return result, skipped


def parse_manual_rows(text, build_qty):
    """
    Manual entry format:
        part_number, placement_qty

    Example:
        288274, 4
        D1QM7602401r7, 2
    """
    rows = []
    errors = []

    totals = {}

    for idx, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line:
            continue

        if "," in line:
            parts = [p.strip() for p in line.split(",")]
        else:
            parts = line.split()

        if len(parts) < 2:
            errors.append(f"Line {idx}: expected part number and placement qty")
            continue

        part_number = normalize_part(parts[0])
        try:
            placement_qty = int(parts[1])
        except ValueError:
            errors.append(f"Line {idx}: placement qty must be a whole number")
            continue

        if not part_number:
            errors.append(f"Line {idx}: missing part number")
            continue

        if placement_qty <= 0:
            errors.append(f"Line {idx}: placement qty must be positive")
            continue

        totals[part_number] = totals.get(part_number, 0) + placement_qty

    for part_number, placement_qty in totals.items():
        rows.append({
            "part_number": part_number,
            "placement_qty": placement_qty,
            "total_required": calculate_required_qty(placement_qty, build_qty),
            "source_line": "manual entry"
        })

    rows.sort(key=lambda x: x["part_number"])
    return rows, errors


# -----------------------------
# GUI Application
# -----------------------------

class AOBOMApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("1180x760")
        self.minsize(1050, 680)

        self.db = TraceabilityDB()
        self.current_job_id = None
        self.current_bom_lines = []
        self.current_pdf_path = None

        self.create_styles()
        self.create_widgets()
        self.refresh_jobs()

    def create_styles(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure("Header.TLabel", font=("Segoe UI", 15, "bold"))
        style.configure("Subheader.TLabel", font=("Segoe UI", 11, "bold"))
        style.configure("Status.TLabel", font=("Segoe UI", 10, "bold"))
        style.configure("Treeview", rowheight=26)
        style.configure("TButton", padding=6)

    def create_widgets(self):
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True)

        self.tab_current = ttk.Frame(self.notebook)
        self.tab_previous = ttk.Frame(self.notebook)
        self.tab_calc = ttk.Frame(self.notebook)

        self.notebook.add(self.tab_current, text="Upload / Current AO")
        self.notebook.add(self.tab_previous, text="Previous AOs")
        self.notebook.add(self.tab_calc, text="Required Qty Calculator")

        self.build_current_tab()
        self.build_previous_tab()
        self.build_calculator_tab()

    # -----------------------------
    # Current AO Tab
    # -----------------------------

    def build_current_tab(self):
        outer = ttk.Frame(self.tab_current, padding=12)
        outer.pack(fill="both", expand=True)

        header = ttk.Label(
            outer,
            text="AI-Assisted AO/BOM Kitting Workflow",
            style="Header.TLabel"
        )
        header.pack(anchor="w")

        desc = ttk.Label(
            outer,
            text=(
                "Create an AO, extract or manually enter BOM lines, calculate required quantities, "
                "then scan parts to verify kit completeness."
            )
        )
        desc.pack(anchor="w", pady=(2, 12))

        top = ttk.LabelFrame(outer, text="1. AO Setup", padding=10)
        top.pack(fill="x", pady=(0, 10))

        ttk.Label(top, text="AO Number:").grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.ao_entry = ttk.Entry(top, width=24)
        self.ao_entry.grid(row=0, column=1, sticky="w", padx=(0, 20))

        ttk.Label(top, text="Build Qty:").grid(row=0, column=2, sticky="w", padx=(0, 6))
        self.build_qty_entry = ttk.Entry(top, width=10)
        self.build_qty_entry.grid(row=0, column=3, sticky="w", padx=(0, 20))
        self.build_qty_entry.insert(0, "1")

        ttk.Button(top, text="Create / Load AO", command=self.create_or_load_job).grid(row=0, column=4, padx=(0, 8))
        ttk.Button(top, text="Upload BOM PDF", command=self.upload_pdf).grid(row=0, column=5, padx=(0, 8))
        ttk.Button(top, text="Extract BOM From PDF", command=self.extract_from_pdf).grid(row=0, column=6, padx=(0, 8))

        self.current_status = ttk.Label(top, text="No AO loaded", style="Status.TLabel")
        self.current_status.grid(row=1, column=0, columnspan=7, sticky="w", pady=(10, 0))

        middle = ttk.PanedWindow(outer, orient="horizontal")
        middle.pack(fill="both", expand=True)

        left = ttk.Frame(middle)
        right = ttk.Frame(middle)

        middle.add(left, weight=2)
        middle.add(right, weight=3)

        manual_frame = ttk.LabelFrame(left, text="2. Manual BOM Entry / AI Extraction Review", padding=10)
        manual_frame.pack(fill="both", expand=True, padx=(0, 8))

        help_text = ttk.Label(
            manual_frame,
            text=(
                "Format: part_number, placement_qty\n"
                "PDF extraction now pulls parts from the Material # column when available.\n"
                "Duplicate part numbers are automatically summed."
            )
        )
        help_text.pack(anchor="w")

        self.manual_text = tk.Text(manual_frame, height=18, wrap="none")
        self.manual_text.pack(fill="both", expand=True, pady=(8, 8))

        sample = "288274, 4\nD1QM7602401r7, 2\nCAP1001, 12\nRES2200, 8"
        self.manual_text.insert("1.0", sample)

        manual_buttons = ttk.Frame(manual_frame)
        manual_buttons.pack(fill="x")

        ttk.Button(manual_buttons, text="Parse Manual BOM", command=self.parse_manual_bom).pack(side="left", padx=(0, 8))
        ttk.Button(manual_buttons, text="Save BOM Lines to AO", command=self.save_bom_to_job).pack(side="left", padx=(0, 8))
        ttk.Button(manual_buttons, text="Export Current BOM CSV", command=self.export_current_bom).pack(side="left")

        bom_frame = ttk.LabelFrame(right, text="3. Calculated BOM Requirements", padding=10)
        bom_frame.pack(fill="both", expand=True)

        columns = ("part", "placements", "required", "scanned", "status")
        self.bom_tree = ttk.Treeview(bom_frame, columns=columns, show="headings", height=16)
        self.bom_tree.heading("part", text="Part Number")
        self.bom_tree.heading("placements", text="Placement Qty")
        self.bom_tree.heading("required", text="Total Required")
        self.bom_tree.heading("scanned", text="Scanned Qty")
        self.bom_tree.heading("status", text="Status")

        self.bom_tree.column("part", width=220)
        self.bom_tree.column("placements", width=110, anchor="center")
        self.bom_tree.column("required", width=110, anchor="center")
        self.bom_tree.column("scanned", width=100, anchor="center")
        self.bom_tree.column("status", width=120, anchor="center")

        bom_scroll = ttk.Scrollbar(bom_frame, orient="vertical", command=self.bom_tree.yview)
        self.bom_tree.configure(yscrollcommand=bom_scroll.set)

        self.bom_tree.pack(side="left", fill="both", expand=True)
        bom_scroll.pack(side="right", fill="y")

        scan_frame = ttk.LabelFrame(outer, text="4. Scan Verification", padding=10)
        scan_frame.pack(fill="x", pady=(10, 0))

        ttk.Label(scan_frame, text="Scan / Enter Part Number:").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.scan_entry = ttk.Entry(scan_frame, width=40)
        self.scan_entry.grid(row=0, column=1, sticky="w", padx=(0, 8))
        self.scan_entry.bind("<Return>", lambda event: self.scan_part())

        ttk.Button(scan_frame, text="Verify Scan", command=self.scan_part).grid(row=0, column=2, padx=(0, 8))
        ttk.Button(scan_frame, text="Refresh Current AO", command=self.refresh_current_bom_from_db).grid(row=0, column=3)

        self.scan_result_label = ttk.Label(scan_frame, text="Ready for scan.", style="Status.TLabel")
        self.scan_result_label.grid(row=1, column=0, columnspan=4, sticky="w", pady=(8, 0))

    def create_or_load_job(self):
        ao_number = self.ao_entry.get().strip()
        build_qty_raw = self.build_qty_entry.get().strip()

        if not ao_number:
            messagebox.showerror("Missing AO", "Please enter an AO number.")
            return

        try:
            build_qty = int(build_qty_raw)
            if build_qty <= 0:
                raise ValueError
        except ValueError:
            messagebox.showerror("Invalid Build Qty", "Build quantity must be a positive whole number.")
            return

        existing = self.db.get_job_by_ao(ao_number)
        if existing:
            self.current_job_id = existing[0]
            self.build_qty_entry.delete(0, tk.END)
            self.build_qty_entry.insert(0, str(existing[2]))
            self.current_status.config(text=f"Loaded AO {existing[1]} | Build Qty {existing[2]} | Status {existing[5]}")
            self.refresh_current_bom_from_db()
            self.refresh_jobs()
            return

        try:
            self.current_job_id = self.db.create_job(
                ao_number=ao_number,
                build_qty=build_qty,
                bom_file=self.current_pdf_path
            )
        except sqlite3.IntegrityError:
            messagebox.showerror("AO Exists", "That AO already exists.")
            return

        self.current_status.config(text=f"Created AO {ao_number} | Build Qty {build_qty} | Status Active")
        self.current_bom_lines = []
        self.refresh_bom_tree()
        self.refresh_jobs()

    def upload_pdf(self):
        path = filedialog.askopenfilename(
            title="Select BOM PDF",
            filetypes=[("PDF Files", "*.pdf"), ("All Files", "*.*")]
        )
        if not path:
            return

        self.current_pdf_path = path
        self.current_status.config(text=f"Selected BOM PDF: {os.path.basename(path)}")

    def extract_from_pdf(self):
        if not self.current_pdf_path:
            messagebox.showerror("No PDF Selected", "Please upload/select a BOM PDF first.")
            return

        build_qty = self.get_build_qty_or_show_error()
        if build_qty is None:
            return

        try:
            raw_text = extract_text_from_pdf(self.current_pdf_path)
        except Exception as exc:
            messagebox.showerror("PDF Extraction Error", str(exc))
            return

        lines, skipped = parse_bom_text(raw_text, build_qty)
        self.current_bom_lines = lines
        self.refresh_bom_tree()

        review_text = []
        for line in lines:
            review_text.append(f"{line['part_number']}, {line['placement_qty']}")

        self.manual_text.delete("1.0", tk.END)
        self.manual_text.insert("1.0", "\n".join(review_text))

        messagebox.showinfo(
            "Extraction Complete",
            f"Extracted {len(lines)} possible BOM lines.\n"
            f"Skipped {len(skipped)} lines.\n\n"
            "Review the manual entry box before saving to the AO."
        )

    def parse_manual_bom(self):
        build_qty = self.get_build_qty_or_show_error()
        if build_qty is None:
            return

        text = self.manual_text.get("1.0", tk.END)
        rows, errors = parse_manual_rows(text, build_qty)

        self.current_bom_lines = rows
        self.refresh_bom_tree()

        if errors:
            messagebox.showwarning(
                "Parsed With Warnings",
                f"Parsed {len(rows)} BOM lines.\n\nWarnings:\n" + "\n".join(errors[:10])
            )
        else:
            messagebox.showinfo("Parsed BOM", f"Parsed {len(rows)} BOM lines successfully.")

    def save_bom_to_job(self):
        if not self.current_job_id:
            messagebox.showerror("No AO Loaded", "Create or load an AO before saving BOM lines.")
            return

        if not self.current_bom_lines:
            messagebox.showerror("No BOM Lines", "Parse or extract BOM lines first.")
            return

        self.db.replace_bom_lines(self.current_job_id, self.current_bom_lines)
        self.refresh_current_bom_from_db()
        self.refresh_jobs()
        messagebox.showinfo("Saved", "BOM lines saved to the current AO.")

    def refresh_current_bom_from_db(self):
        if not self.current_job_id:
            return

        db_lines = self.db.get_bom_lines(self.current_job_id)
        self.current_bom_lines = []
        for row in db_lines:
            line_id, part, placements, required, scanned, complete, source_line = row
            self.current_bom_lines.append({
                "id": line_id,
                "part_number": part,
                "placement_qty": placements,
                "total_required": required,
                "scanned_qty": scanned,
                "is_complete": complete,
                "source_line": source_line
            })

        self.refresh_bom_tree()

    def refresh_bom_tree(self):
        for item in self.bom_tree.get_children():
            self.bom_tree.delete(item)

        for line in self.current_bom_lines:
            scanned = line.get("scanned_qty", 0)
            complete = line.get("is_complete", 0)
            status = "Complete" if complete else "Open"
            self.bom_tree.insert(
                "",
                "end",
                values=(
                    line["part_number"],
                    line["placement_qty"],
                    line["total_required"],
                    scanned,
                    status
                )
            )

    def scan_part(self):
        if not self.current_job_id:
            messagebox.showerror("No AO Loaded", "Create or load an AO before scanning.")
            return

        scanned = self.scan_entry.get().strip()
        if not scanned:
            return

        result = self.db.record_scan(self.current_job_id, scanned)
        self.db.mark_job_complete_if_ready(self.current_job_id)

        self.scan_result_label.config(text=result["message"])
        self.scan_entry.delete(0, tk.END)
        self.refresh_current_bom_from_db()
        self.refresh_jobs()

    def get_build_qty_or_show_error(self):
        try:
            build_qty = int(self.build_qty_entry.get().strip())
            if build_qty <= 0:
                raise ValueError
            return build_qty
        except ValueError:
            messagebox.showerror("Invalid Build Qty", "Build quantity must be a positive whole number.")
            return None

    def export_current_bom(self):
        if not self.current_bom_lines:
            messagebox.showerror("No BOM Lines", "There are no BOM lines to export.")
            return

        path = filedialog.asksaveasfilename(
            title="Export Current BOM",
            defaultextension=".csv",
            filetypes=[("CSV Files", "*.csv")]
        )
        if not path:
            return

        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["Part Number", "Placement Qty", "Total Required", "Scanned Qty", "Status"])
            for line in self.current_bom_lines:
                writer.writerow([
                    line["part_number"],
                    line["placement_qty"],
                    line["total_required"],
                    line.get("scanned_qty", 0),
                    "Complete" if line.get("is_complete", 0) else "Open"
                ])

        messagebox.showinfo("Exported", f"Exported BOM to:\n{path}")

    # -----------------------------
    # Previous AO Tab
    # -----------------------------

    def build_previous_tab(self):
        outer = ttk.Frame(self.tab_previous, padding=12)
        outer.pack(fill="both", expand=True)

        ttk.Label(outer, text="Previous AOs / Traceability Review", style="Header.TLabel").pack(anchor="w")
        ttk.Label(
            outer,
            text="Review saved AOs, calculated BOM requirements, scan results, and completion status."
        ).pack(anchor="w", pady=(2, 12))

        top = ttk.Frame(outer)
        top.pack(fill="x", pady=(0, 8))

        ttk.Button(top, text="Refresh AO List", command=self.refresh_jobs).pack(side="left")
        ttk.Button(top, text="Open Selected AO", command=self.open_selected_previous_ao).pack(side="left", padx=(8, 0))
        ttk.Button(top, text="Export Selected AO Report", command=self.export_selected_ao_report).pack(side="left", padx=(8, 0))

        split = ttk.PanedWindow(outer, orient="vertical")
        split.pack(fill="both", expand=True)

        jobs_frame = ttk.LabelFrame(split, text="AO List", padding=8)
        detail_frame = ttk.LabelFrame(split, text="AO Detail", padding=8)

        split.add(jobs_frame, weight=1)
        split.add(detail_frame, weight=2)

        columns = ("ao", "build", "status", "created", "file")
        self.jobs_tree = ttk.Treeview(jobs_frame, columns=columns, show="headings", height=8)
        self.jobs_tree.heading("ao", text="AO Number")
        self.jobs_tree.heading("build", text="Build Qty")
        self.jobs_tree.heading("status", text="Status")
        self.jobs_tree.heading("created", text="Created")
        self.jobs_tree.heading("file", text="BOM File")

        self.jobs_tree.column("ao", width=150)
        self.jobs_tree.column("build", width=90, anchor="center")
        self.jobs_tree.column("status", width=110, anchor="center")
        self.jobs_tree.column("created", width=180)
        self.jobs_tree.column("file", width=420)

        self.jobs_tree.pack(fill="both", expand=True)
        self.jobs_tree.bind("<Double-1>", lambda event: self.open_selected_previous_ao())

        self.previous_job_ids = {}

        detail_columns = ("part", "placements", "required", "scanned", "status")
        self.detail_tree = ttk.Treeview(detail_frame, columns=detail_columns, show="headings", height=10)
        self.detail_tree.heading("part", text="Part Number")
        self.detail_tree.heading("placements", text="Placement Qty")
        self.detail_tree.heading("required", text="Total Required")
        self.detail_tree.heading("scanned", text="Scanned Qty")
        self.detail_tree.heading("status", text="Status")

        self.detail_tree.column("part", width=220)
        self.detail_tree.column("placements", width=110, anchor="center")
        self.detail_tree.column("required", width=110, anchor="center")
        self.detail_tree.column("scanned", width=100, anchor="center")
        self.detail_tree.column("status", width=120, anchor="center")

        self.detail_tree.pack(fill="both", expand=True)

        self.scan_history = tk.Text(detail_frame, height=8, wrap="word")
        self.scan_history.pack(fill="both", expand=True, pady=(8, 0))

    def refresh_jobs(self):
        if not hasattr(self, "jobs_tree"):
            return

        for item in self.jobs_tree.get_children():
            self.jobs_tree.delete(item)

        self.previous_job_ids = {}

        for row in self.db.list_jobs():
            job_id, ao, build_qty, status, created, bom_file = row
            item_id = self.jobs_tree.insert(
                "",
                "end",
                values=(ao, build_qty, status, created, os.path.basename(bom_file) if bom_file else "")
            )
            self.previous_job_ids[item_id] = job_id

    def open_selected_previous_ao(self):
        selected = self.jobs_tree.selection()
        if not selected:
            messagebox.showerror("No Selection", "Select an AO first.")
            return

        item_id = selected[0]
        job_id = self.previous_job_ids.get(item_id)
        if not job_id:
            return

        self.load_previous_detail(job_id)

    def load_previous_detail(self, job_id):
        for item in self.detail_tree.get_children():
            self.detail_tree.delete(item)

        lines = self.db.get_bom_lines(job_id)
        for row in lines:
            line_id, part, placements, required, scanned, complete, source_line = row
            self.detail_tree.insert(
                "",
                "end",
                values=(part, placements, required, scanned, "Complete" if complete else "Open")
            )

        scans = self.db.get_scans(job_id)
        self.scan_history.delete("1.0", tk.END)

        if not scans:
            self.scan_history.insert("1.0", "No scan history yet.")
            return

        for scanned_value, scan_result, scanned_at, matched_part in scans:
            self.scan_history.insert(
                tk.END,
                f"{scanned_at} | {scan_result} | Scanned: {scanned_value} | Match: {matched_part or 'None'}\n"
            )

    def export_selected_ao_report(self):
        selected = self.jobs_tree.selection()
        if not selected:
            messagebox.showerror("No Selection", "Select an AO first.")
            return

        job_id = self.previous_job_ids.get(selected[0])
        job = self.db.get_job_by_id(job_id)
        if not job:
            return

        path = filedialog.asksaveasfilename(
            title="Export AO Report",
            defaultextension=".csv",
            initialfile=f"AO_{job[1]}_traceability_report.csv",
            filetypes=[("CSV Files", "*.csv")]
        )
        if not path:
            return

        lines = self.db.get_bom_lines(job_id)
        scans = self.db.get_scans(job_id)

        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)

            writer.writerow(["AO Report"])
            writer.writerow(["AO Number", job[1]])
            writer.writerow(["Build Qty", job[2]])
            writer.writerow(["BOM File", job[3]])
            writer.writerow(["Created At", job[4]])
            writer.writerow(["Status", job[5]])
            writer.writerow([])

            writer.writerow(["BOM Requirements"])
            writer.writerow(["Part Number", "Placement Qty", "Total Required", "Scanned Qty", "Status", "Source Line"])
            for row in lines:
                line_id, part, placements, required, scanned, complete, source_line = row
                writer.writerow([part, placements, required, scanned, "Complete" if complete else "Open", source_line])
            writer.writerow([])

            writer.writerow(["Scan History"])
            writer.writerow(["Scanned Value", "Result", "Scanned At", "Matched Part"])
            for scanned_value, scan_result, scanned_at, matched_part in scans:
                writer.writerow([scanned_value, scan_result, scanned_at, matched_part or ""])

        messagebox.showinfo("Exported", f"AO report exported to:\n{path}")

    # -----------------------------
    # Calculator Tab
    # -----------------------------

    def build_calculator_tab(self):
        outer = ttk.Frame(self.tab_calc, padding=16)
        outer.pack(fill="both", expand=True)

        ttk.Label(outer, text="Required Quantity Calculator", style="Header.TLabel").pack(anchor="w")
        ttk.Label(
            outer,
            text="Quick calculator using: placements × build qty + 5% + 510"
        ).pack(anchor="w", pady=(2, 16))

        form = ttk.LabelFrame(outer, text="Inputs", padding=12)
        form.pack(anchor="w", fill="x")

        ttk.Label(form, text="Placement Qty:").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=4)
        self.calc_placements = ttk.Entry(form, width=14)
        self.calc_placements.grid(row=0, column=1, sticky="w", pady=4)

        ttk.Label(form, text="Build Qty:").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=4)
        self.calc_build_qty = ttk.Entry(form, width=14)
        self.calc_build_qty.grid(row=1, column=1, sticky="w", pady=4)
        self.calc_build_qty.insert(0, "1")

        ttk.Button(form, text="Calculate", command=self.run_calculator).grid(row=2, column=0, columnspan=2, sticky="w", pady=(10, 4))

        self.calc_result = ttk.Label(outer, text="", style="Header.TLabel")
        self.calc_result.pack(anchor="w", pady=(18, 0))

        explanation = (
            "Example: placement qty 4 and build qty 10\n"
            "4 × 10 = 40\n"
            "40 + 5% = 42\n"
            "42 + 510 = 552 total required"
        )
        ttk.Label(outer, text=explanation).pack(anchor="w", pady=(20, 0))

    def run_calculator(self):
        try:
            placements = int(self.calc_placements.get().strip())
            build_qty = int(self.calc_build_qty.get().strip())
            if placements <= 0 or build_qty <= 0:
                raise ValueError
        except ValueError:
            messagebox.showerror("Invalid Input", "Placement qty and build qty must be positive whole numbers.")
            return

        result = calculate_required_qty(placements, build_qty)
        self.calc_result.config(text=f"Total Required: {result}")


def main():
    app = AOBOMApp()
    app.mainloop()


if __name__ == "__main__":
    main()
