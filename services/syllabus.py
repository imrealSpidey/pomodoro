from __future__ import annotations

import re
from typing import Any, Iterable

FULL_SUBJECT_LABEL = "Full Subject / Mixed"

SUBJECTS: tuple[str, ...] = (
    "Anatomy",
    "Physiology",
    "Biochemistry",
    "Pathology",
    "Pharmacology",
    "Microbiology",
    "Forensic Medicine (FMT)",
    "Community Medicine (PSM)",
    "General Medicine",
    "General Surgery",
    "OBG",
    "Paediatrics",
    "Ophthalmology",
    "ENT",
    "Orthopaedics",
    "Dermatology (DVL)",
    "Psychiatry",
    "Anaesthesiology",
    "Radiodiagnosis & Radiotherapy",
    "General / Mixed",
)

SYLLABUS_TOPICS: dict[str, tuple[str, ...]] = {
    "Anatomy": (
        "General Anatomy & Histology",
        "Embryology & Development",
        "Upper Limb & Brachial Plexus",
        "Lower Limb",
        "Thorax",
        "Abdomen",
        "Pelvis & Perineum",
        "Head & Neck",
        "Neuroanatomy",
        "Genetics & Radiological Anatomy",
    ),
    "Physiology": (
        "General & Cell Physiology",
        "Nerve & Muscle Physiology",
        "Blood & Body Fluids",
        "Cardiovascular System (CVS)",
        "Respiratory System",
        "Renal Physiology & Acid-Base",
        "Gastrointestinal (GIT)",
        "Endocrine & Reproductive",
        "CNS & Special Senses",
    ),
    "Biochemistry": (
        "Cell Biology & Bioenergetics",
        "Enzymes & Kinetics",
        "Carbohydrate Metabolism",
        "Lipid Metabolism",
        "Amino Acid & Protein Metabolism",
        "Nucleotide Metabolism",
        "Vitamins, Minerals & Nutrition",
        "Molecular Biology & Genetics",
        "Lab Techniques & Acid-Base",
    ),
    "Pathology": (
        "Cell Injury & Adaptation",
        "Inflammation & Wound Healing",
        "Hemodynamics & Shock",
        "Immunopathology & Amyloidosis",
        "Neoplasia",
        "Genetics & Pediatric Pathology",
        "RBC & Anemias",
        "WBC, Leukemias & Lymphomas",
        "Bleeding Disorders & Blood Bank",
        "CVS & Respiratory Pathology",
        "GI & Hepatobiliary Pathology",
        "Renal Pathology",
        "Endocrine, Breast & CNS Pathology",
    ),
    "Pharmacology": (
        "General Pharmacology (PK/PD)",
        "Autonomic Nervous System (ANS)",
        "Cardiovascular Drugs",
        "Renal & Diuretics",
        "CNS & Psychopharmacology",
        "Antimicrobials & Chemotherapy",
        "Anti-TB, Anti-Malarial & Antivirals",
        "Endocrine & Diabetes Drugs",
        "Autacoids, NSAIDs & Respiratory",
        "Anticancer, Immunomodulators & Toxicology",
    ),
    "Microbiology": (
        "General Microbiology & Sterilization",
        "Immunology & Vaccines",
        "Gram-Positive Bacteria",
        "Gram-Negative Bacteria",
        "Mycobacteria, Spirochetes & Anaerobes",
        "Virology (DNA & RNA Viruses)",
        "Mycology (Fungi)",
        "Parasitology (Protozoa & Helminths)",
        "Clinical Diagnostics & HAIs",
    ),
    "Forensic Medicine (FMT)": (
        "Identification & Medico-legal Autopsy",
        "Thanatology & Post-Mortem Changes",
        "Mechanical & Firearm Injuries",
        "Regional & Traffic Injuries",
        "Asphyxial Deaths & Drowning",
        "Sexual Jurisprudence & Offenses",
        "Medical Ethics, Acts & Negligence",
        "Toxicology & Antidotes",
    ),
    "Community Medicine (PSM)": (
        "Health, Disease & Prevention",
        "Epidemiology & Study Designs",
        "Biostatistics & Tests",
        "Screening of Disease",
        "Communicable Diseases & UIP",
        "Non-Communicable Diseases",
        "National Health Programs (NTEP/NVBDCP/NHM)",
        "Demography, Family Planning & MCH",
        "Nutrition & Food Fortification",
        "Environment, Water & Occupational Health",
        "Health Planning & Management",
    ),
    "General Medicine": (
        "Cardiology & ECG",
        "Respiratory Medicine & TB",
        "Gastroenterology & Hepatology",
        "Nephrology & Electrolytes",
        "Neurology & Stroke",
        "Endocrinology & Diabetes",
        "Hematology",
        "Rheumatology & Immunology",
        "Infectious Diseases & HIV",
        "Emergency & Critical Care",
        "Poisoning & Toxicology",
    ),
    "General Surgery": (
        "Wounds, Shock & Trauma (ATLS)",
        "Burns & Fluid Resuscitation",
        "Breast",
        "Thyroid, Parathyroid & Adrenals",
        "Esophagus & Stomach",
        "Intestines, Appendix & Acute Abdomen",
        "Hepatobiliary & Pancreas",
        "Hernias, Abdominal Wall & Vascular",
        "Urology & Genitourinary Surgery",
        "Neurosurgery & Cardiothoracic",
        "Surgical Oncology & General Principles",
    ),
    "OBG": (
        "Normal Pregnancy & Antenatal Care",
        "Medical Disorders in Pregnancy",
        "APH, PPH & Obstetric Emergencies",
        "Labor, Malpresentations & Puerperium",
        "Menstrual Disorders, PCOS & Amenorrhea",
        "Fibroids, Endometriosis & Prolapse",
        "Gynaecological Oncology",
        "Contraception & Infertility",
        "Pelvic Infections & Operative OBG",
    ),
    "Paediatrics": (
        "Growth & Developmental Milestones",
        "Neonatology & Resuscitation (NRP)",
        "Nutritional Disorders & PEM",
        "Immunization & Childhood Infections",
        "Pediatric Cardiology (CHD)",
        "Pediatric Nephrology, GI & Respiratory",
        "Pediatric Neurology & Emergencies",
        "Pediatric Hematology & Genetics",
    ),
    "Ophthalmology": (
        "Optics, Refraction & Strabismus",
        "Conjunctiva, Eyelids & Lacrimal",
        "Cornea & Sclera",
        "Lens & Cataract",
        "Glaucoma",
        "Uvea, Retina & Vitreous",
        "Neuro-Ophthalmology & Community Eye",
    ),
    "ENT": (
        "Ear Anatomy, Audiology & Tuning Fork",
        "CSOM, Otosclerosis & Vertigo",
        "Nose, Paranasal Sinuses & Epistaxis",
        "Pharynx, Tonsils & Sleep Apnea",
        "Larynx, Vocal Cords & Airway",
        "Head & Neck Masses & Salivary",
    ),
    "Orthopaedics": (
        "Fracture Healing & Complications",
        "Upper Limb Trauma",
        "Lower Limb & Pelvis Trauma",
        "Spine, IVDP & Pott's Spine",
        "Bone & Joint Infections",
        "Bone Tumors",
        "Metabolic Bone Disease & Arthritis",
        "Pediatric Orthopedics & Nerve Injuries",
    ),
    "Dermatology (DVL)": (
        "Skin Lesions & Eczema",
        "Papulosquamous (Psoriasis/Lichen Planus)",
        "Vesiculobullous (Pemphigus/Pemphigoid)",
        "Bacterial, Viral & Fungal Infections",
        "Scabies & Infestations",
        "Leprosy (Hansen's Disease)",
        "Sexually Transmitted Infections (STIs)",
        "Pigmentary, Hair/Nail & Drug Eruptions",
    ),
    "Psychiatry": (
        "Psychopathology & Classification",
        "Schizophrenia & Psychotic Disorders",
        "Mood Disorders (MDD & Bipolar)",
        "Anxiety, OCD & Stress Disorders",
        "Substance Use & Withdrawal",
        "Somatoform, Sleep & Eating Disorders",
        "Child Psychiatry & Psychopharmacology",
    ),
    "Anaesthesiology": (
        "Pre-Op Evaluation & ASA Grading",
        "Airway Management & Intubation",
        "Inhalational & IV Anesthetics",
        "Neuromuscular Blockers & Reversal",
        "Local & Regional Anesthesia (Spinal/Epidural)",
        "Monitoring, Capnography & BLS/ACLS",
    ),
    "Radiodiagnosis & Radiotherapy": (
        "Imaging Physics (X-ray, USG, CT, MRI)",
        "Chest & Cardiovascular Radiology",
        "GI & Abdominal Signs",
        "MSK & Trauma Radiology",
        "Neuroradiology & Head CT",
        "Obs/GU Radiology & Radiotherapy",
    ),
    "General / Mixed": (
        "Grand Test (GT)",
        "Mixed Subject QBank",
        "Rapid Revision / BTR",
        "Mock Exam / PYQs",
    ),
}

SUBJECT_ALIASES: dict[str, str] = {
    "anatomy": "Anatomy",
    "anat": "Anatomy",
    "physiology": "Physiology",
    "physio": "Physiology",
    "biochemistry": "Biochemistry",
    "biochem": "Biochemistry",
    "pathology": "Pathology",
    "path": "Pathology",
    "patho": "Pathology",
    "pharmacology": "Pharmacology",
    "pharma": "Pharmacology",
    "pharm": "Pharmacology",
    "microbiology": "Microbiology",
    "micro": "Microbiology",
    "forensic": "Forensic Medicine (FMT)",
    "forensic medicine": "Forensic Medicine (FMT)",
    "forensic medicine & toxicology": "Forensic Medicine (FMT)",
    "forensic medicine and toxicology": "Forensic Medicine (FMT)",
    "fmt": "Forensic Medicine (FMT)",
    "psm": "Community Medicine (PSM)",
    "spm": "Community Medicine (PSM)",
    "community medicine": "Community Medicine (PSM)",
    "preventive & social medicine": "Community Medicine (PSM)",
    "preventive and social medicine": "Community Medicine (PSM)",
    "medicine": "General Medicine",
    "gen med": "General Medicine",
    "general medicine": "General Medicine",
    "internal medicine": "General Medicine",
    "surgery": "General Surgery",
    "gen surg": "General Surgery",
    "general surgery": "General Surgery",
    "obg": "OBG",
    "obgy": "OBG",
    "obgyn": "OBG",
    "obs & gynae": "OBG",
    "obstetrics & gynaecology": "OBG",
    "obstetrics and gynaecology": "OBG",
    "obstetrics & gynecology": "OBG",
    "obstetrics and gynecology": "OBG",
    "pediatrics": "Paediatrics",
    "paediatrics": "Paediatrics",
    "peds": "Paediatrics",
    "paeds": "Paediatrics",
    "ophthalmology": "Ophthalmology",
    "ophthal": "Ophthalmology",
    "eye": "Ophthalmology",
    "ent": "ENT",
    "otorhinolaryngology": "ENT",
    "orthopedics": "Orthopaedics",
    "orthopaedics": "Orthopaedics",
    "ortho": "Orthopaedics",
    "dermatology": "Dermatology (DVL)",
    "dvl": "Dermatology (DVL)",
    "derma": "Dermatology (DVL)",
    "derm": "Dermatology (DVL)",
    "skin": "Dermatology (DVL)",
    "skin & vd": "Dermatology (DVL)",
    "psychiatry": "Psychiatry",
    "psych": "Psychiatry",
    "anesthesia": "Anaesthesiology",
    "anaesthesia": "Anaesthesiology",
    "anesthesiology": "Anaesthesiology",
    "anaesthesiology": "Anaesthesiology",
    "radiology": "Radiodiagnosis & Radiotherapy",
    "radio": "Radiodiagnosis & Radiotherapy",
    "radiodiagnosis": "Radiodiagnosis & Radiotherapy",
    "radiotherapy": "Radiodiagnosis & Radiotherapy",
    "radiodiagnosis & radiotherapy": "Radiodiagnosis & Radiotherapy",
    "general": "General / Mixed",
    "general study": "General / Mixed",
    "mixed": "General / Mixed",
    "general / mixed": "General / Mixed",
    "gt": "General / Mixed",
    "grand test": "General / Mixed",
}

_CANONICAL_LOWER: dict[str, str] = {s.lower(): s for s in SUBJECTS}


def normalize_subject(raw: str | None) -> str | None:
    """Resolve a user or legacy subject string to one of the 20 canonical subjects when possible."""
    if not raw:
        return None
    cleaned = re.sub(r"\s+", " ", raw.strip())
    if not cleaned:
        return None
    low = cleaned.lower()
    if low in _CANONICAL_LOWER:
        return _CANONICAL_LOWER[low]
    if low in SUBJECT_ALIASES:
        return SUBJECT_ALIASES[low]

    # Try prefix before "-" or ":" (e.g. legacy "Pathology - Inflammation" -> "Pathology")
    prefix = re.split(r"[-:]", cleaned, maxsplit=1)[0].strip().lower()
    if prefix in _CANONICAL_LOWER:
        return _CANONICAL_LOWER[prefix]
    if prefix in SUBJECT_ALIASES:
        return SUBJECT_ALIASES[prefix]
    return None


def subject_sql_variants(canonical_subject: str) -> list[str]:
    """Return lowercase variants (canonical + legacy aliases) that map to canonical_subject."""
    canon = normalize_subject(canonical_subject) or canonical_subject.strip()
    variants = {canon.lower()}
    for alias, target in SUBJECT_ALIASES.items():
        if target == canon:
            variants.add(alias.lower())
    return sorted(variants)


def normalize_topic_key(topic_name: str) -> str:
    return re.sub(r"\s+", " ", topic_name.strip()).lower()


def resolve_builtin_topic(subject: str, raw_topic: str | None) -> str | None:
    """Match a built-in topic for subject case-insensitively, or return cleaned topic."""
    if not raw_topic:
        return None
    cleaned = re.sub(r"\s+", " ", raw_topic.strip())
    if not cleaned or cleaned.lower() in ("full subject", "full subject / mixed", "all", "all topics", "none"):
        return None
    topics = SYLLABUS_TOPICS.get(subject, ())
    key = cleaned.lower()
    for t in topics:
        if t.lower() == key:
            return t
    return cleaned[:80]


def get_builtin_topics(subject: str) -> tuple[str, ...]:
    return SYLLABUS_TOPICS.get(subject, ())


def format_subject_topic(subject: str | None, topic: str | None = None) -> str:
    subj = (subject or "").strip() or "General / Mixed"
    top = (topic or "").strip()
    if top and top.lower() != FULL_SUBJECT_LABEL.lower():
        return f"{subj} · {top}"
    return subj


def build_topic_dropdown_choices(
    subject: str,
    custom_topics: Iterable[str] = (),
    *,
    include_full_subject: bool = True,
    include_create_option: bool = False,
    max_total: int = 25,
) -> list[tuple[str, str, bool]]:
    """
    Build strictly <= 25 (label, value, is_custom) options for Discord Select menus.
    Built-in syllabus topics appear first, followed by MRU/popular custom topics up to max_total.
    """
    reserved = (1 if include_full_subject else 0) + (1 if include_create_option else 0)
    cap = max(1, max_total - reserved)

    choices: list[tuple[str, str, bool]] = []
    seen_keys: set[str] = set()

    if include_full_subject:
        choices.append((f"📚 {FULL_SUBJECT_LABEL}", "__full__", False))

    for t in get_builtin_topics(subject):
        if len([c for c in choices if c[1] not in ("__full__", "__custom__")]) >= cap:
            break
        k = normalize_topic_key(t)
        if k not in seen_keys:
            seen_keys.add(k)
            choices.append((t[:100], t[:100], False))

    for ct in custom_topics:
        if len([c for c in choices if c[1] not in ("__full__", "__custom__")]) >= cap:
            break
        clean = re.sub(r"\s+", " ", str(ct).strip())
        if not clean:
            continue
        k = normalize_topic_key(clean)
        if k not in seen_keys:
            seen_keys.add(k)
            choices.append((f"🏷️ {clean[:95]}", clean[:100], True))

    if include_create_option:
        choices.append(("➕ Create New Custom Topic...", "__custom__", False))

    return choices[:max_total]


def filter_subject_choices(current: str) -> list[str]:
    q = current.strip().lower()
    matches = [s for s in SUBJECTS if q in s.lower()] if q else list(SUBJECTS)
    return matches[:25]


async def filter_topic_choices(
    db: Any,
    guild_id: int | None,
    subject_raw: str | None,
    current: str,
) -> list[str]:
    q = current.strip().lower()
    subj = normalize_subject(subject_raw) if subject_raw else None
    candidates: list[str] = []
    if subj:
        candidates.extend(get_builtin_topics(subj))
        if guild_id is not None:
            customs = await db.list_custom_topics(guild_id, subj, limit=30)
            candidates.extend(str(r["topic_name"]) for r in customs)
    else:
        for s in SUBJECTS:
            candidates.extend(get_builtin_topics(s))
        if guild_id is not None:
            customs = await db.list_custom_topics(guild_id, None, limit=30)
            candidates.extend(str(r["topic_name"]) for r in customs)

    seen: set[str] = set()
    out: list[str] = []
    for t in candidates:
        tl = t.lower()
        if tl in seen:
            continue
        if not q or q in tl:
            seen.add(tl)
            out.append(t[:80])
            if len(out) >= 25:
                break
    return out


def infer_subject_from_topic(raw_topic: str) -> str | None:
    """Return canonical subject if `raw_topic` uniquely matches a built-in syllabus topic."""
    t_low = raw_topic.strip().lower()
    matches = [
        s for s, tlist in SYLLABUS_TOPICS.items()
        if any(t.lower() == t_low for t in tlist)
    ]
    return matches[0] if len(matches) == 1 else None

