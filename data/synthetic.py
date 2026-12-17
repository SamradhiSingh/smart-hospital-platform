"""Synthetic data (fixed seed). Every person here is made up. Used by each service's seed step."""
import random

RNG = random.Random(2026)
PASSWORD = "Passw0rd!"  # synthetic demo users only

DEPARTMENTS = [("general_medicine", "General Medicine"), ("dermatology", "Dermatology"), ("cardiology", "Cardiology"),
               ("orthopaedics", "Orthopaedics"), ("paediatrics", "Paediatrics"), ("emergency", "Emergency")]
DOCTORS = [("D-11", "Dr Asha Rao", "general_medicine"), ("D-12", "Dr Vikram Sen", "dermatology"),
           ("D-13", "Dr Neha Kapoor", "cardiology"), ("D-14", "Dr Arjun Pillai", "orthopaedics"),
           ("D-15", "Dr Meera Iyer", "paediatrics"), ("D-16", "Dr Kabir Das", "emergency"),
           ("D-17", "Dr Ritu Malhotra", "dermatology")]
PATIENTS = [("P-1001", "Anita", "Verma", "1988-04-12", "9000000001", ["penicillin"]),
            ("P-1002", "Rahul", "Nair", "1975-11-02", "9000000002", []),
            ("P-1003", "Sara", "Khan", "1992-07-21", "9000000003", ["sulfa"]),
            ("P-1004", "Dev", "Joshi", "1960-01-30", "9000000004", ["aspirin"])]
USERS = [("patient1", "patient", "P-1001"), ("patient2", "patient", "P-1002"), ("reception", "receptionist", None),
         ("drrao", "doctor", None), ("drsen", "doctor", None), ("nurse", "nurse", None), ("labtech", "lab_technician", None),
         ("pharmacist", "pharmacist", None), ("billing", "billing_officer", None), ("admin", "administrator", None),
         ("sre", "sre", None)]
DOCTOR_USERS = {"drrao": "D-11", "drsen": "D-12"}
DRUGS = [("DR-1", "Paracetamol 500mg", "analgesic", 500, 50, 2.0), ("DR-2", "Amoxicillin 500mg", "antibiotic", 200, 40, 8.0),
         ("DR-3", "Ibuprofen 400mg", "analgesic", 300, 40, 3.0), ("DR-4", "Warfarin 5mg", "anticoagulant", 60, 20, 12.0),
         ("DR-5", "Aspirin 75mg", "antiplatelet", 400, 50, 1.5), ("DR-6", "Metformin 500mg", "antidiabetic", 300, 40, 4.0),
         ("DR-7", "Cetirizine 10mg", "antihistamine", 150, 30, 2.5), ("DR-8", "Clarithromycin 500mg", "antibiotic", 25, 20, 20.0)]
LAB_TESTS = {  # test: (group, unit, low, high, critical_low, critical_high, price)
    "haemoglobin": ("haematology", "g/dL", 12.0, 16.0, 7.0, 20.0, 150),
    "wbc": ("haematology", "10^9/L", 4.0, 11.0, 2.0, 30.0, 150),
    "potassium": ("biochemistry", "mmol/L", 3.5, 5.1, 2.5, 6.5, 200),
    "glucose": ("biochemistry", "mg/dL", 70, 140, 40, 450, 120),
    "creatinine": ("biochemistry", "mg/dL", 0.6, 1.3, 0.2, 5.0, 220),
}
WARDS = [("W-GEN", "General Ward", 10), ("W-ICU", "ICU", 4), ("W-PAED", "Paediatric Ward", 6)]
TARIFF = {"consultation": 500, "bed_day": 1500, "icu_day": 6000, "admission_fee": 1000}
