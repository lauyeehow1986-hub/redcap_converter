# Architecture Design: Cross-Database REDCap CDISC ODM 1.3.1 XML Metadata Diff

**Date:** 2026-12-15  
**Scope:** Extend `redcap_dict_diff.py`, `redcap_converter.html` (embedded `RedcapDictDiff`), `redcap_gui_server.py`, and `redcap_mcp_server.py` to ingest and compare **REDCap Metadata-Only XML (CDISC ODM 1.3.1 + `redcap:` extensions)** alongside standard Data Dictionary CSV/TSVs (`xml_vs_xml`, `csv_vs_csv`, and cross-format `csv_vs_xml`), while preserving 100% Python-vs-JS parity, zero external dependencies, and strict offline safety.

---

## 1. Motivation & Cross-Database Gap Closed by XML

A standard 18-column REDCap Data Dictionary CSV captures field definitions, forms, choices, validations, branching logic, calculations, PHI identifier flags, matrices, and action tags, **but omits project-level longitudinal and repeating topology**. When migrating or harmonizing projects across two distinct REDCap servers, exporting **Project Setup → Copy or Back Up the Project → Metadata Only (XML)** produces a CDISC ODM 1.3.1 XML snapshot containing:
- `<GlobalVariables>` project settings (`IsLongitudinal`, `HasRepeatingInstrumentsOrEvents`, `RecordAutonumberingEnabled`, `SecondaryUniqueField`, `CustomRecordLabel`, `<redcap:MissingDataCodes>`, `<redcap:RepeatingInstrumentsAndEvents>`, `<redcap:SurveysGroup>`).
- `<MetaDataVersion>` structure (`<StudyEventDef>` + `<FormRef>` designations + Arms, `<FormDef>`, `<ItemGroupDef>`, `<ItemDef>` + `redcap:*` attributes + `<RangeCheck>` + `<CodeList>`).

Integrating XML parsing into the existing normalized schema enables side-by-side comparison of **two full REDCap projects across different databases**, plus **CSV-vs-XML** comparisons (e.g., comparing an uploaded site XML against a shared template CSV).

---

## 2. Unified `DictionarySchema` v2

Both `parse_dictionary_csv(...)` and `parse_dictionary_xml(...)` normalize into the same schema contract so all field-level diff rules, probable rename detection, broken cross-reference audits, and CSV/HTML reports work identically:

```json
{
  "schema_format": "redcap_csv_dictionary_v1 | redcap_odm_xml_v1",
  "label": "...",
  "filename": "...",
  "detected_columns": ["..."],
  "field_count": 0,
  "form_count": 0,
  "record_id_field": "study_id",
  "forms": ["demographics", "vitals"],
  "fields": ["... 18 canonical columns + row_index, form_index, choices, action_tags, annotation_note ..."],
  "warnings": [],
  "project_metadata": null
}
```

When `schema_format == "redcap_odm_xml_v1"`, `project_metadata` is populated:
- `study_name` (`<StudyName>`)
- `is_longitudinal` (`bool` normalized from `1` / `true` / `yes`)
- `has_repeating` (`bool`)
- `record_autonumbering` (`bool`)
- `secondary_unique_field` (`str`)
- `custom_record_label` (`str`)
- `arms`: `[{"arm_num": "1", "arm_name": "Arm 1"}]`
- `events`: `[{"unique_event_name": "baseline_arm_1", "event_name": "Baseline", "arm_num": "1", "arm_name": "Arm 1", "day_offset": "0", "offset_min": "0", "offset_max": "0", "forms": ["demographics"]}]`
- `event_form_mappings`: `{"baseline_arm_1": ["demographics", "vitals"]}`
- `repeating_events`: `[{"unique_event_name": "unsched_arm_1", "custom_label": "[visit_dt]"}]`
- `repeating_instruments`: `[{"unique_event_name": "baseline_arm_1", "form_name": "medications", "custom_label": "[med_name]"}]` (for classic non-longitudinal projects, `unique_event_name` is normalized to `""`)
- `missing_data_codes`: `[{"code": "UNK", "label": "Unknown", "index": 0}]` (parsed via `parse_choices`)
- `surveys`: `{"demographics": {"form_name": "demographics", "title": "...", "survey_enabled": true}}`

---

## 3. XML Security & CSV-vs-XML Normalization Rules

1. **XXE & Entity-Expansion Defense (Zero Trust):** Before invoking `xml.etree.ElementTree` (Python) or `parseXmlSimple` (JS), reject any payload containing `<!DOCTYPE` or `<!ENTITY` (case-insensitive) with a deterministic error.
2. **Namespace Agnosticism:** Match elements and attributes by XML **local name** (`{uri}LocalName` -> `LocalName` in Python, `tag.split(":").pop()` in JS) so both standard `https://projectredcap.org` and offline URN/test namespaces parse identically. Also remain offline-safe: never write `http://` or `https://` URLs inside `redcap_converter.html` or generated HTML audit reports.
3. **Auto-Generated Completion Items Skipped:** REDCap ODM XML emits `<ItemDef OID="<form>_complete" redcap:Variable="<form>_complete">` at the end of each form, whereas Data Dictionary CSVs omit them. Both parsers skip these synthetic status variables cleanly (while still keeping `<form>_complete` in the broken-reference allowlist) so `csv_vs_xml` produces zero false deleted/added field noise.
4. **Multi-ItemDef Checkboxes Deduplicated:** REDCap ODM XML exports one `<ItemDef>` per checkbox choice (`OID="symp___1"`, `OID="symp___2"`, each carrying `redcap:Variable="symp"` and `redcap:FieldType="checkbox"`). Deduplicate by `variable_field_name`: prefer `redcap:CheckboxChoices` if present, or synthesize `code, label | ...` from the sibling checkbox `<ItemDef>` items (`CodeListRef` or `OID` suffix + `<Question><TranslatedText>`).
5. **18-Column Field Mapping Parity:**
   - `<Question><TranslatedText>` → `field_label`
   - `redcap:SectionHeader` → `section_header`
   - `redcap:FieldType` (fallback mapped from ODM `DataType`) → `field_type`
   - `choices_calculations_or_slider_labels`: `redcap:Calculation` (`calc`/`sql`), `redcap:SliderLabels` (`slider`), `redcap:CheckboxChoices` (`checkbox`), `<CodeListRef>` (`radio`/`dropdown`), `""` (`yesno`/`truefalse`)
   - `redcap:FieldNote` → `field_note`
   - `redcap:TextValidationType` (fallback `redcap:ShowSliderNumber` for sliders / autocomplete flag) → `text_validation_type_or_show_slider_number`
   - `<RangeCheck SoftHard="..." Comparator="GE|GT|LE|LT"><CheckValue>` → `text_validation_min` / `text_validation_max`
   - `redcap:Identifier`, `redcap:BranchingLogic`, `redcap:RequiredField`, `redcap:CustomAlignment`, `redcap:QuestionNumber`, `redcap:MatrixGroupName`, `redcap:MatrixRanking`, `redcap:FieldAnnotation` → exact canonical keys.

---

## 4. Project-Level Diff Rules & Cross-Format Handling

`diff_dictionaries` sets `meta.comparison_mode`:
- **`xml_vs_xml`**: Compares both all 18-column field metadata AND `project_metadata`, populating `project_changes[]` **and** appending each project change into `changes[]` (using `attribute="project_metadata"` / `form_a`/`form_b` context) so KPI severity counts and Diff CSV export reflect everything consistently:
  - `is_longitudinal` toggled → `critical` (`project_longitudinal_changed`)
  - `secondary_unique_field` changed → `high` (`project_setting_changed`)
  - `record_autonumbering` / `custom_record_label` changed → `low` (`project_setting_changed`)
  - `missing_data_codes` removed or code recoded → `critical`; label edited or code added → `medium`
  - `arms` removed → `critical` (`arm_removed`); added → `medium` (`arm_added`); renamed → `low` (`arm_renamed`)
  - `events` removed or moved across arms → `critical` (`event_removed` / `event_arm_changed`); added → `medium` (`event_added`); label/offset edited → `low` (`event_metadata_changed`)
  - `event_form_mappings` (shared events): form undesignated from event → `critical` (`event_form_removed`); form newly designated → `medium` (`event_form_added`)
  - `repeating_events` / `repeating_instruments`: repeating designation removed → `critical` (`repeating_config_removed`); added → `high` (`repeating_config_added`); custom label edited → `low` (`repeating_label_changed`)
  - `surveys`: enabled/disabled → `high` (`survey_status_changed`); title changed → `low` (`survey_setting_changed`)
- **`csv_vs_xml`**: Performs complete 18-column field/form/rename/broken-ref comparison and surfaces a clear blue banner noting that only one side provided `project_metadata` (XML), so event/repeating topology could not be paired.
- **`csv_vs_csv`**: Unchanged behavior with existing amber Cross-Database CSV Scope Notice.

---

## 5. Pure-JS XML Parser for Offline & Node.js Parity

To avoid divergence between browser `DOMParser` and Node.js test harnesses (and avoid any dependency), `REDCAP_DICT_DIFF_ENGINE` embeds a self-contained deterministic XML tree parser (`parseXmlSimple`) supporting UTF-8 BOM, XML declarations (`<?xml ...?>`), comments (`<!-- ... -->`), `<![CDATA[...]]>`, self-closing tags, entity unescaping (`&amp;`, `&lt;`, `&gt;`, `&quot;`, `&apos;`, `&#...;`, `&#x...;`), and `<!DOCTYPE`/`<!ENTITY` rejection — guaranteeing 100% Python-vs-JS output equality.
