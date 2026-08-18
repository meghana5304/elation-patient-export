"""
Elation EHR Patient Export
- Reads existing downloaded CSV
- Connects to existing Brave browser session
- Gets Diagnosis + ICD codes from Problem List for each patient
- Outputs clean CSV

FIXES IN THIS VERSION:

Bug 1 (FIXED - real scraper bug):
  The old regex `\\[([A-Z]\\d{2}[\\.\\d]+)` stopped matching at the first
  non-digit/non-period character, so 7th-character ICD-10 extensions
  like S70.91XA or S49.90XA were silently truncated to S70.91 / S49.90.
  Fixed by extending the pattern to capture trailing letters/digits.

Bug 2 (CONFIRMED NOT A BUG - it's a data reality):
  Inspected the live DOM for patients with diagnoses but no extracted
  ICD code. Elation's own markup for these problems looks like:
      <span class="el8ProblemDescription">Pain in hip</span>
      <span class="el8CodeSmaller"></span>
  The code container exists but is empty - Elation has no ICD-10 code
  on file for that problem (it was never coded by a provider). There is
  no hidden attribute or tooltip holding the missing code; it's simply
  absent. So the previous version of the script wasn't failing to find
  codes that exist - they really don't exist for these problems.

  What WAS a real bug, however, was how the previous script stored
  results: diagnoses and codes were each joined into two separate
  " | " and ", " strings independently. Since some diagnoses have a
  code and some don't, the two lists drift out of alignment (e.g. 18
  diagnoses but only 6 codes), making it impossible to tell which
  diagnosis maps to which code, or which has none.

  FIX: diagnoses and codes are now stored as paired tuples. Each
  diagnosis gets EXACTLY one corresponding code slot. If Elation has
  no code for a problem, that slot is explicitly written as
  "NO ICD CODE ON FILE" instead of being silently dropped/blank, so a
  1:1 correspondence is always preserved and missing codes are visible
  and intentional rather than ambiguous.
"""
import asyncio
import csv
import re
from datetime import datetime, date
from playwright.async_api import async_playwright

# Set to True to test with only 10 patients first
TEST_MODE = False
TEST_COUNT = 10
ELATION_URL   = "https://app.elationemr.com"
INPUT_CSV     = "Patient List Export - 1094206644617220 - 2026-07-13-01-11-50.csv"
OUTPUT_CSV    = f"elation_export_{datetime.now().strftime('%Y%m%d_%H%M')}.csv"
NO_CODE_LABEL = "NO ICD CODE ON FILE"

MIN_AGE = 65
MIN_CHRONIC_CONDITIONS = 2

# Case-insensitive substring match against "Insurance Carrier - Insurance Plan"
INSURANCE_KEYWORDS = [
    "1199",
    "medicare",
    "healthfirst",
    "fidelis",
    "hmo",
    "aetna",
    "humana",
    "united healthcare",
    "unitedhealthcare",
    "blue cross blue shield",
    "anthem blue cross",
    "empire blue cross",
    "emblemhealth",
    "ghi",
    "metroplus",
    "molina",
    "vns choice",
    "elderplan",
]

# CMS Chronic Conditions Warehouse (CCW) 27-condition list.
# Each condition matches on either an ICD-10 code prefix (from the
# Problem List's extracted code) or a plain-text keyword (fallback for
# problems Elation has no ICD-10 code on file for - see Bug 2 above).
CHRONIC_CONDITIONS = {
    "Alcohol Abuse":                  {"icd_prefixes": ["F10"],                              "keywords": ["alcohol abuse", "alcohol dependence", "alcohol use disorder"]},
    "Alzheimer's/Dementia":           {"icd_prefixes": ["G30", "F01", "F02", "F03", "G31"],   "keywords": ["alzheimer", "dementia"]},
    "Anemia":                         {"icd_prefixes": ["D50", "D51", "D52", "D53", "D55", "D56", "D57", "D58", "D59", "D60", "D61", "D62", "D63", "D64"], "keywords": ["anemia", "anaemia"]},
    "Asthma":                         {"icd_prefixes": ["J45"],                               "keywords": ["asthma"]},
    "Atrial Fibrillation":            {"icd_prefixes": ["I48"],                               "keywords": ["atrial fibrillation", "afib"]},
    "Autism Spectrum Disorder":       {"icd_prefixes": ["F84"],                               "keywords": ["autism"]},
    "Benign Prostatic Hyperplasia":   {"icd_prefixes": ["N40"],                               "keywords": ["benign prostatic hyperplasia", "bph"]},
    "Cancer":                         {"icd_prefixes": ["C50", "C18", "C19", "C20", "C34", "C61", "C54"], "keywords": ["breast cancer", "colorectal cancer", "colon cancer", "lung cancer", "prostate cancer", "endometrial cancer"]},
    "Cataract":                       {"icd_prefixes": ["H25", "H26"],                        "keywords": ["cataract"]},
    "Chronic Kidney Disease":         {"icd_prefixes": ["N18"],                               "keywords": ["chronic kidney disease", "ckd"]},
    "COPD":                           {"icd_prefixes": ["J44", "J41", "J42", "J43"],          "keywords": ["copd", "chronic obstructive pulmonary", "emphysema", "chronic bronchitis"]},
    "Depression":                     {"icd_prefixes": ["F32", "F33"],                        "keywords": ["depression", "depressive disorder"]},
    "Diabetes":                       {"icd_prefixes": ["E10", "E11", "E13"],                 "keywords": ["diabetes", "diabetic"]},
    "Drug Abuse/Substance Use":       {"icd_prefixes": ["F11", "F12", "F13", "F14", "F15", "F16", "F18", "F19"], "keywords": ["drug abuse", "substance abuse", "substance use disorder", "opioid use disorder"]},
    "Heart Failure":                  {"icd_prefixes": ["I50"],                               "keywords": ["heart failure", "chf", "congestive heart failure"]},
    "Chronic Hepatitis":              {"icd_prefixes": ["B18"],                               "keywords": ["chronic hepatitis", "hepatitis b", "hepatitis c"]},
    "HIV/AIDS":                       {"icd_prefixes": ["B20"],                               "keywords": ["hiv", "aids"]},
    "Hyperlipidemia":                 {"icd_prefixes": ["E78"],                               "keywords": ["hyperlipidemia", "dyslipidemia", "high cholesterol"]},
    "Hypertension":                   {"icd_prefixes": ["I10", "I11", "I12", "I13", "I15"],   "keywords": ["hypertension", "high blood pressure"]},
    "Hip/Pelvic Fracture":            {"icd_prefixes": ["S72", "S32"],                        "keywords": ["hip fracture", "pelvic fracture"]},
    "Ischemic Heart Disease":         {"icd_prefixes": ["I20", "I21", "I22", "I23", "I24", "I25"], "keywords": ["ischemic heart disease", "coronary artery disease", "cad"]},
    "Migraine/Chronic Headache":      {"icd_prefixes": ["G43", "G44"],                        "keywords": ["migraine", "chronic headache"]},
    "Multiple Sclerosis":             {"icd_prefixes": ["G35", "G36", "G37"],                 "keywords": ["multiple sclerosis"]},
    "Obesity":                        {"icd_prefixes": ["E66"],                               "keywords": ["obesity", "morbid obesity"]},
    "Osteoporosis":                   {"icd_prefixes": ["M80", "M81"],                        "keywords": ["osteoporosis"]},
    "Rheumatoid Arthritis/Osteoarthritis": {"icd_prefixes": ["M05", "M06", "M15", "M16", "M17", "M18", "M19"], "keywords": ["rheumatoid arthritis", "osteoarthritis"]},
    "Schizophrenia/Psychotic Disorders": {"icd_prefixes": ["F20", "F21", "F22", "F23", "F24", "F25", "F28", "F29"], "keywords": ["schizophrenia", "psychotic disorder"]},
    "Stroke/TIA":                     {"icd_prefixes": ["I63", "I65", "I66", "I67", "G45"],   "keywords": ["stroke", "transient ischemic attack", "cva"]},
}

def insurance_qualifies(insurance_str):
    text = (insurance_str or "").lower()
    return any(keyword in text for keyword in INSURANCE_KEYWORDS)

def classify_chronic_conditions(diagnoses_str, codes_list):
    """
    Given the pipe-joined diagnosis names and the list of extracted ICD
    codes for a patient, return the set of distinct CCW condition
    categories present. Matches by ICD-10 code prefix first; falls back
    to a keyword match against the diagnosis text for problems with no
    code on file (see Bug 2 note above - this is common in this data).
    """
    matched = set()
    diag_lower = diagnoses_str.lower()

    for condition, rule in CHRONIC_CONDITIONS.items():
        if any(code.upper().startswith(prefix) for code in codes_list for prefix in rule["icd_prefixes"]):
            matched.add(condition)
            continue
        if any(keyword in diag_lower for keyword in rule["keywords"]):
            matched.add(condition)

    return matched

def calculate_age(dob_str):
    try:
        dob = datetime.strptime(dob_str.strip(), "%Y-%m-%d").date()
        today = date.today()
        return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
    except:
        return ""

def normalize_gender(g):
    g = g.strip().upper()
    if g == "M": return "Male"
    if g == "F": return "Female"
    if g == "O": return "Other"
    return g

def parse_insurance(carrier, plan):
    carrier = carrier.strip()
    plan = plan.strip()
    if carrier and plan and plan not in ["-", "N/A", ""]:
        return f"{carrier} - {plan}"
    return carrier or ""

def load_input_csv():
    patients = []
    with open(INPUT_CSV, "r", encoding="utf-8") as f:
        lines = f.readlines()

    # First line contains filter description + header separated by comma
    # Format: "Showing Patients...Exported on ...,Id,First Name,..."
    first_line = lines[0].strip()

    # Find where the actual header starts (at "Id,")
    header_start = first_line.find(',Id,')
    if header_start == -1:
        header_start = first_line.find('Id,')
        header = first_line[header_start:]
    else:
        header = first_line[header_start+1:]  # skip the leading comma

    headers = list(csv.reader([header]))[0]

    # Data rows start from line 1
    reader = csv.reader(lines[1:])

    for row in reader:
        if not row or len(row) < 5:
            continue

        # Handle leading empty column
        if row[0] == '':
            row = row[1:]

        if len(row) < len(headers):
            continue

        row_dict = dict(zip(headers, row))

        patient_id  = row_dict.get("Id", "").strip()
        first       = row_dict.get("First Name", "").strip()
        middle      = row_dict.get("Middle Name", "").strip()
        last        = row_dict.get("Last Name", "").strip()
        dob         = row_dict.get("DOB", "").strip()
        gender      = row_dict.get("Gender", "").strip()
        phone1      = row_dict.get("Phone #1", "").strip()
        phone2      = row_dict.get("Phone #2", "").strip()
        last_seen   = row_dict.get("Last Seen", "").strip()
        ins_carrier     = row_dict.get("Insurance Carrier", "").strip()
        ins_plan        = row_dict.get("Insurance Plan", "").strip()
        ins_group       = row_dict.get("Insurance Group", "").strip()
        ins_member_id   = row_dict.get("Insurance Member ID", "").strip()
        sec_ins_carrier = row_dict.get("Secondary Insurance Carrier", "").strip()
        sec_ins_plan    = row_dict.get("Secondary Insurance Plan", "").strip()
        sec_ins_group   = row_dict.get("Secondary Insurance Group", "").strip()
        sec_ins_member_id = row_dict.get("Secondary Insurance Member ID", "").strip()

        full_name = f"{first} {middle} {last}".replace("  ", " ").strip()
        age       = calculate_age(dob)
        phone     = phone1 or phone2
        dos       = last_seen[:10] if last_seen else ""
        insurance = parse_insurance(ins_carrier, ins_plan)
        secondary_insurance = parse_insurance(sec_ins_carrier, sec_ins_plan)

        if patient_id and full_name and full_name != " ":
            patients.append({
                "patient_id":            patient_id,
                "full_name":             full_name,
                "age":                   age,
                "gender":                normalize_gender(gender),
                "contact":               phone,
                "dob":                   dob,
                "last_dos":              dos,
                "insurance":             insurance,
                "insurance_group":       ins_group,
                "insurance_member_id":   ins_member_id,
                "secondary_insurance":         secondary_insurance,
                "secondary_insurance_group":   sec_ins_group,
                "secondary_insurance_member_id": sec_ins_member_id,
            })

    return patients

async def get_diagnosis_from_patient(page, patient_id):
    """
    Visit patient page and extract Problem List from left sidebar.
    Returns (diagnoses_str, codes_str, codes_list) where diagnoses_str
    and codes_str are parallel strings whose Nth entries correspond -
    codes that don't exist in Elation are written as NO_CODE_LABEL
    rather than dropped, so the two strings never drift out of
    alignment. codes_list is the same codes minus NO_CODE_LABEL
    entries, for programmatic matching (e.g. chronic condition rules).
    """
    pairs = []  # list of (diagnosis, code) tuples, one per problem

    max_retries = 3
    for attempt in range(max_retries):
        try:
            url = f"{ELATION_URL}/patient/{patient_id}/"
            await page.goto(url, timeout=60000, wait_until="domcontentloaded")

            # Wait for the Problem List section to actually render before
            # reading it. The old fixed 2-second wait_for_timeout was a
            # guess, not a real readiness check - if Elation's JS-rendered
            # sidebar took longer than 2s to populate (slower network,
            # browser load, etc.), the script would silently scrape an
            # empty/not-yet-populated DOM and return nothing, even though
            # the patient genuinely has problems on file. This happened
            # in practice (Gladys Abreu-Hernandez has a fully populated
            # Problem List in Elation but came back blank in the CSV).
            try:
                await page.wait_for_selector("#problem-section", timeout=15000)
                # Give any inner content (links) a brief moment to attach
                # after the container itself appears.
                await page.wait_for_timeout(800)
            except Exception:
                # Section never appeared - could be a patient with a
                # genuinely empty Problem List, or a slow/failed render.
                # Don't fail outright; let the evaluate() below run and
                # naturally return an empty list, but this is a much
                # stronger signal than the old silent timeout.
                print(f"        ⚠️ #problem-section did not appear for patient {patient_id}")

            # Extract Problem List using confirmed selector #problem-section a
            problems = await page.evaluate('''() => {
                const links = document.querySelectorAll("#problem-section a");
                return Array.from(links)
                    .map(a => a.innerText.trim())
                    .filter(t => t && t !== "Fix");
            }''')

            for prob in problems:
                if not prob:
                    continue

                # BUG 1 FIX: capture the full ICD code including any
                # 7th-character extension (letters/digits after the
                # decimal portion), e.g. S70.91XA, S49.90XA - not just
                # the truncated S70.91 / S49.90 the old regex produced.
                icd_match = re.findall(
                    r'\[([A-Z]\d{2}(?:\.\d{1,4})?[A-Z0-9]{0,2})',
                    prob
                )

                # Diagnosis name - everything before the [ bracket
                diag_clean = prob.split('[')[0].strip()
                diag_clean = re.sub(r'Last addressed:.*', '', diag_clean).strip()

                if not diag_clean:
                    continue

                # BUG 2: confirmed not a scraper bug - Elation genuinely
                # has no code on file for some problems (empty
                # el8CodeSmaller span in the DOM, verified directly).
                # Rather than silently dropping these or letting the
                # diagnosis/code lists drift out of sync, pair each
                # diagnosis with exactly one code slot, explicitly
                # marked when no code exists.
                code = icd_match[0] if icd_match else NO_CODE_LABEL
                pairs.append((diag_clean, code))

                # Rare case: a single problem entry has more than one
                # bracketed code (handles edge cases like combined
                # codes if they ever split into multiple matches).
                for extra_code in icd_match[1:]:
                    pairs.append((diag_clean, extra_code))

            break  # Success - exit retry loop

        except Exception as e:
            if attempt < max_retries - 1:
                print(f"        Timeout, retrying ({attempt+2}/{max_retries})...")
                await page.wait_for_timeout(3000)
            else:
                print(f"        Failed after {max_retries} attempts, skipping...")

    # Remove duplicate (diagnosis, code) pairs while preserving order
    seen = []
    for pair in pairs:
        if pair not in seen:
            seen.append(pair)

    diagnoses_str = " | ".join(d for d, c in seen)
    codes_str     = ", ".join(c for d, c in seen)
    codes_list    = [c for d, c in seen if c != NO_CODE_LABEL]

    return diagnoses_str, codes_str, codes_list

async def main():
    print("=" * 55)
    print("  Elation EHR Patient Export")
    print("=" * 55)

    # Load patients from CSV
    print("\nLoading patient list from CSV...")
    try:
        patients = load_input_csv()
        print(f"✅ Loaded {len(patients)} patients.")
    except Exception as e:
        print(f"❌ Error loading CSV: {e}")
        print(f"Make sure '{INPUT_CSV}' is in the same folder!")
        return

    print("\nConnecting to existing Brave browser session...")
    print("Make sure Brave was opened with: --remote-debugging-port=9222")

    async with async_playwright() as p:
        try:
            # Try connecting to existing Brave browser
            browser = await p.chromium.connect_over_cdp("http://localhost:9222")
            context = browser.contexts[0]

            # Find the Elation tab specifically
            page = None
            for p_tab in context.pages:
                if "elationemr.com" in p_tab.url:
                    page = p_tab
                    print(f"✅ Found Elation tab: {p_tab.url}")
                    break

            if not page:
                page = await context.new_page()
                print("⚠️ No Elation tab found. Please log into Elation in the browser...")
                await page.goto(f"{ELATION_URL}/login/")
                input("Press ENTER after you've logged in...")

            print("✅ Connected to Brave browser!")

        except Exception as e:
            print(f"❌ Could not connect to Brave: {e}")
            print("Launching new Chromium browser instead...")
            browser = await p.chromium.launch(headless=False)
            context = await browser.new_context()
            page    = await context.new_page()
            await page.goto(f"{ELATION_URL}/login/")
            print("Please log into Elation in the browser window that just opened...")
            print("Enter your email, get the 2FA code, and complete login.")
            input("Press ENTER here after you've successfully logged in...")

        try:
            if TEST_MODE:
                patients = patients[:TEST_COUNT]
                print(f"🧪 TEST MODE: Processing only {TEST_COUNT} patients")

            # Filter on age + insurance BEFORE hitting Elation for anyone -
            # these come straight from the input CSV, so this is free and
            # cuts out patients who can't possibly qualify before we spend
            # a page load per patient scraping their Problem List.
            candidates = [
                p for p in patients
                if isinstance(p["age"], int) and p["age"] >= MIN_AGE
                and insurance_qualifies(p["insurance"])
            ]
            print(f"\n[2/3] {len(candidates)}/{len(patients)} patients pass age >= {MIN_AGE} "
                  f"and insurance criteria. Checking their diagnoses for "
                  f"{MIN_CHRONIC_CONDITIONS}+ chronic conditions...")
            results = []
            skipped_chronic = 0

            columns = [
                "Full Name", "Age", "Gender", "Contact Number",
                "Date of Visit (DOS)", "Insurance", "Insurance Group", "Insurance Member ID",
                "Secondary Insurance", "Secondary Insurance Group", "Secondary Insurance Member ID",
                "Diagnosis", "Diagnosis ICD Codes",
                "Chronic Conditions Count", "Chronic Conditions Matched",
            ]

            with open(OUTPUT_CSV, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=columns)
                writer.writeheader()

                for i, p_data in enumerate(candidates):
                    print(f"    [{i+1}/{len(candidates)}] {p_data['full_name']}...", end="\r")

                    diagnosis, icd_codes, codes_list = await get_diagnosis_from_patient(page, p_data["patient_id"])

                    chronic_matched = classify_chronic_conditions(diagnosis, codes_list)
                    if len(chronic_matched) < MIN_CHRONIC_CONDITIONS:
                        skipped_chronic += 1
                        continue

                    row = {
                        "Full Name":                  p_data["full_name"],
                        "Age":                        p_data["age"],
                        "Gender":                      p_data["gender"],
                        "Contact Number":              p_data["contact"],
                        "Date of Visit (DOS)":         p_data["last_dos"],
                        "Insurance":                   p_data["insurance"],
                        "Insurance Group":             p_data["insurance_group"],
                        "Insurance Member ID":         p_data["insurance_member_id"],
                        "Secondary Insurance":         p_data["secondary_insurance"],
                        "Secondary Insurance Group":   p_data["secondary_insurance_group"],
                        "Secondary Insurance Member ID": p_data["secondary_insurance_member_id"],
                        "Diagnosis":                   diagnosis,
                        "Diagnosis ICD Codes":         icd_codes,
                        "Chronic Conditions Count":    len(chronic_matched),
                        "Chronic Conditions Matched":  ", ".join(sorted(chronic_matched)),
                    }
                    writer.writerow(row)
                    f.flush()  # Save immediately after each patient
                    results.append(row)

            print(f"\n\n✅ Done! {len(results)} patients matched all 3 criteria, "
                  f"saved to {OUTPUT_CSV}")
            print(f"   ({len(patients) - len(candidates)} excluded on age/insurance, "
                  f"{skipped_chronic} excluded on <{MIN_CHRONIC_CONDITIONS} chronic conditions)")

        except Exception as e:
            print(f"\n❌ Error: {e}")
            raise

if __name__ == "__main__":
    asyncio.run(main()) 