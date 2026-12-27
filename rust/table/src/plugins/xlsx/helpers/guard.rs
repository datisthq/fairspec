use std::collections::{BTreeMap, HashMap};
use std::fs::File;
use std::io::{BufReader, Read, Seek, SeekFrom};
use std::sync::{LazyLock, Mutex};

use encoding_rs::{Decoder, UTF_8};
use fairspec_metadata::{Error, Result};
use indexmap::IndexMap;
use regex::{Captures, Regex};
use zip::{CompressionMethod, ZipArchive};

pub const MAX_SHEET_CELLS: i128 = 50_000_000;

/// Fails when the workbook's sheets span more cells than a load can hold: calamine
/// allocates every cell between the first and the last used one before returning, so a
/// tiny file naming a far cell would abort the process.
pub fn assert_sheet_size(path: &str) -> Result<()> {
    let metadata = std::fs::metadata(path)?;
    let modified = metadata
        .modified()
        .ok()
        .and_then(|time| time.duration_since(std::time::UNIX_EPOCH).ok())
        .map_or(0, |duration| duration.as_nanos());
    let key = (path.to_string(), metadata.len(), modified);
    if CHECKED.lock().unwrap().contains_key(&key) {
        return Ok(());
    }

    // Not a zip archive: calamine then reads it as xls, which caps a sheet's size
    if get_is_zip_file(path)? {
        let file = BufReader::new(File::open(path)?);
        let mut archive = ZipArchive::new(file).map_err(create_zip_error)?;
        assert_archive_size(&mut archive, count_central_directory_entries(path)?)?;
    }

    let mut checked = CHECKED.lock().unwrap();
    checked.insert(key, ());
    while checked.len() > MAX_CHECKED {
        checked.shift_remove_index(0);
    }
    Ok(())
}

type CheckedKey = (String, u64, u128);

static CHECKED: LazyLock<Mutex<IndexMap<CheckedKey, ()>>> =
    LazyLock::new(|| Mutex::new(IndexMap::new()));
const MAX_CHECKED: usize = 64;
const MAX_REST_LENGTH: usize = 1 << 24;
const MAX_DEPTH: usize = 10_000;
const CHUNK_SIZE: usize = 1 << 20;

static XLSX_SHEET: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^xl/worksheets/[^/]+\.xml$").unwrap());
static RELATIONSHIPS: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?s)^((?:.*/)?)_rels/[^/]*\.rels$").unwrap());

// A tag here holds no "<", even quoted, so nothing can hide the tag after it. A "<" that opens
// none of these is the last group, and fails the file: it is what makes a missed tag impossible
static TOKEN: LazyLock<Regex> = LazyLock::new(|| {
    let name = r#"[^ \t\r\n<>"'/=]"#;
    Regex::new(&format!(
        r#"(?s)<!--.*?-->|<!\[CDATA\[.*?\]\]>|<\?[^?>].*?\?>|<(/?)([^ \t\r\n<>"'/=!?]{name}*)((?:[ \t\r\n]+{name}+[ \t\r\n]*=[ \t\r\n]*(?:"[^"<]*"|'[^'<]*'))*)[ \t\r\n]*(/?)>|(<)"#
    ))
    .unwrap()
});
static ATTRIBUTE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"([^ \t\r\n<>"'/=]+)[ \t\r\n]*=[ \t\r\n]*("[^"<]*"|'[^'<]*')"#).unwrap()
});
static XLSX_FAST_TAG: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r#"<(?:[^ \t\r\n<>:]*:)?c(?:[ \t\r\n]+r="([A-Za-z]{1,3})([0-9]{1,7})"(?:[ \t\r\n]+(?:s|t|cm|vm|ph)="[^"<]*")*[ \t\r\n]*/?>|[ \t\r\n/>])"#,
    )
    .unwrap()
});

fn assert_archive_size(
    archive: &mut ZipArchive<BufReader<File>>,
    entry_count: Option<usize>,
) -> Result<()> {
    if entry_count.is_some_and(|count| count != archive.len()) {
        return Err(create_duplicate_error());
    }

    let mut by_name: HashMap<String, usize> = HashMap::new();
    for index in 0..archive.len() {
        let file = archive.by_index_raw(index).map_err(create_zip_error)?;
        let name = normalize_name(&file.name().map_err(create_zip_error)?);
        if by_name.insert(name, index).is_some() {
            return Err(create_duplicate_error());
        }
    }

    if by_name.contains_key("xl/workbook.bin") {
        return Err(Error::Load(
            "Spreadsheet format xlsb is not supported".to_string(),
        ));
    }

    // calamine opens the sheets the workbook's relationships name, wherever they live, and
    // finds the workbook itself through `_rels/.rels`, so any part may be the workbook
    let mut sheets: IndexMap<String, usize> = by_name
        .iter()
        .filter(|(name, _)| XLSX_SHEET.is_match(name))
        .map(|(name, index)| (name.clone(), *index))
        .collect();
    sheets.sort_keys();
    for (name, &index) in &by_name {
        if !name.ends_with(".rels") {
            continue;
        }
        // A backslash in the workbook's own name is a slash here, so its folder is unknown
        let captures = RELATIONSHIPS
            .captures(name)
            .filter(|captures| !format!("/{}", &captures[1]).contains("/_rels/"))
            .ok_or_else(|| {
                Error::Load("Spreadsheet archive has an ambiguous relationships name".to_string())
            })?;
        let mut reader = RelationshipReader {
            folder: captures[1].to_string(),
            targets: Vec::new(),
        };
        scan_zip_entry(archive, index, XmlScanner::new(&mut reader))?;
        for target in reader.targets {
            let Some(&index) = by_name.get(&target) else {
                return Err(Error::Load(
                    "Spreadsheet archive misses a sheet it names".to_string(),
                ));
            };
            sheets.insert(target, index);
        }
    }

    let mut total = 0;
    for &index in sheets.values() {
        let mut fast_scanner = XlsxFastScanner::default();
        scan_zip_entry(archive, index, &mut fast_scanner)?;
        total += match fast_scanner.count() {
            Some(count) if total + count <= MAX_SHEET_CELLS => count,
            _ => {
                let mut scanner = XlsxScanner::new(total);
                scan_zip_entry(archive, index, XmlScanner::new(&mut scanner))?;
                scanner.bounds.count()
            }
        };
    }

    if let Some(&index) = by_name.get("content.xml") {
        let mut scanner = OdsScanner::new(total);
        scan_zip_entry(archive, index, XmlScanner::new(&mut scanner))?;
    }

    Ok(())
}

// calamine looks a part up without regard to case or to the kind of slash
fn normalize_name(name: &str) -> String {
    name.replace('\\', "/").to_lowercase()
}

/// Python's `zipfile.is_zipfile`: an end of central directory record in the file's tail.
fn get_is_zip_file(path: &str) -> Result<bool> {
    Ok(find_end_record(path)?.is_some())
}

fn find_end_record(path: &str) -> Result<Option<Vec<u8>>> {
    let mut file = File::open(path)?;
    let length = file.metadata()?.len();
    let tail_length = length.min(22 + 65_535);
    file.seek(SeekFrom::Start(length - tail_length))?;
    let mut tail = Vec::new();
    file.read_to_end(&mut tail)?;
    Ok(tail
        .windows(4)
        .rposition(|window| window == b"PK\x05\x06")
        .filter(|&position| tail.len() - position >= 22)
        .map(|position| tail[position..].to_vec()))
}

/// The entry count the end record states; the zip crate silently keeps one entry of each
/// duplicated name, so a mismatch reveals duplicates. A zip64 archive states no count.
fn count_central_directory_entries(path: &str) -> Result<Option<usize>> {
    let Some(record) = find_end_record(path)? else {
        return Ok(None);
    };
    let count = u16::from_le_bytes([record[10], record[11]]);
    Ok((count != u16::MAX).then_some(count as usize))
}

fn scan_zip_entry(
    archive: &mut ZipArchive<BufReader<File>>,
    index: usize,
    mut scanner: impl TagScanner,
) -> Result<()> {
    let mut file = archive.by_index(index).map_err(create_zip_error)?;
    if !matches!(
        file.compression(),
        CompressionMethod::Stored | CompressionMethod::Deflated
    ) {
        return Err(Error::Load(
            "Spreadsheet archive uses an unsupported compression method".to_string(),
        ));
    }

    let mut rest = String::new();
    let mut decoder = UTF_8.new_decoder_without_bom_handling();
    let mut chunk = vec![0; CHUNK_SIZE];
    loop {
        let size = read_chunk(&mut file, &mut chunk)?;
        let is_final = size == 0;

        // Neither is legal in XML: they mark UTF-16, which calamine cannot read, and
        // ISO-2022-JP, whose escapes could hide a tag
        if memchr::memchr2(0x00, 0x1b, &chunk[..size]).is_some() {
            return Err(create_malformed_error());
        }
        rest += &decode_chunk(&mut decoder, &chunk[..size], is_final);

        // A tag cannot hold "<", so only the text from the last one can be incomplete, or a
        // comment, CDATA section or instruction, which can hold it
        let mut cut = if is_final {
            rest.len()
        } else {
            rest.rfind('<').unwrap_or(0)
        };
        for captures in scanner.get_pattern().captures_iter(&rest[..cut]) {
            if let Some(broken) = captures.get(5)
                && !is_final
                && ["<!--", "<![CDATA[", "<?"]
                    .iter()
                    .any(|opening| rest[broken.start()..].starts_with(opening))
            {
                cut = broken.start();
                break;
            }
            scanner.on_tag(&captures)?;
        }
        rest.drain(..cut);
        if rest.len() > MAX_REST_LENGTH {
            return Err(create_malformed_error());
        }

        if is_final {
            return scanner.finish();
        }
    }
}

fn read_chunk(reader: &mut impl Read, chunk: &mut [u8]) -> Result<usize> {
    let mut size = 0;
    while size < chunk.len() {
        let read = reader.read(&mut chunk[size..])?;
        if read == 0 {
            break;
        }
        size += read;
    }
    Ok(size)
}

fn decode_chunk(decoder: &mut Decoder, bytes: &[u8], last: bool) -> String {
    let capacity = decoder
        .max_utf8_buffer_length(bytes.len())
        .unwrap_or(bytes.len() * 3 + 16);
    let mut text = String::with_capacity(capacity);
    let _ = decoder.decode_to_string(bytes, &mut text, last);
    text
}

fn create_zip_error(error: zip::result::ZipError) -> Error {
    Error::Load(format!("Spreadsheet archive is not valid: {error}"))
}

fn create_duplicate_error() -> Error {
    Error::Load("Spreadsheet archive has duplicate entries".to_string())
}

fn create_size_error() -> Error {
    Error::Load(format!(
        "Sheet is too large to load: it spans more than {MAX_SHEET_CELLS} cells"
    ))
}

fn create_malformed_error() -> Error {
    Error::Load("Spreadsheet markup is malformed".to_string())
}

/// The used range of a sheet; every growth checks the cells it spans, plus `offset`.
struct Bounds {
    offset: i128,
    min_row: i128,
    max_row: i128,
    min_col: i128,
    max_col: i128,
}

impl Bounds {
    fn new(offset: i128) -> Self {
        Self {
            offset,
            min_row: i128::MAX,
            max_row: 0,
            min_col: i128::MAX,
            max_col: 0,
        }
    }

    fn count(&self) -> i128 {
        if self.max_row == 0 {
            return 0;
        }
        let rows = self.max_row - self.min_row + 1;
        rows.saturating_mul(self.max_col - self.min_col + 1)
    }

    fn add(&mut self, from_row: i128, to_row: i128, from_col: i128, to_col: i128) -> Result<()> {
        if from_row >= self.min_row
            && to_row <= self.max_row
            && from_col >= self.min_col
            && to_col <= self.max_col
        {
            return Ok(());
        }
        self.min_row = self.min_row.min(from_row);
        self.max_row = self.max_row.max(to_row);
        self.min_col = self.min_col.min(from_col);
        self.max_col = self.max_col.max(to_col);
        if self.offset.saturating_add(self.count()) > MAX_SHEET_CELLS {
            return Err(create_size_error());
        }
        Ok(())
    }
}

trait TagScanner {
    fn get_pattern(&self) -> &'static Regex;
    fn on_tag(&mut self, captures: &Captures) -> Result<()>;
    fn finish(&mut self) -> Result<()> {
        Ok(())
    }
}

/// Writers put r="A1" first on every cell, so the used range comes from a single regex.
/// It counts empty cells too, an upper bound: on no answer the exact scan runs.
struct XlsxFastScanner {
    is_exact: bool,
    letters: std::collections::HashSet<String>,
    min_row: i128,
    max_row: i128,
}

impl Default for XlsxFastScanner {
    fn default() -> Self {
        Self {
            is_exact: true,
            letters: Default::default(),
            min_row: i128::MAX,
            max_row: 0,
        }
    }
}

impl XlsxFastScanner {
    fn count(&self) -> Option<i128> {
        if !self.is_exact {
            return None;
        }
        let cols = || {
            self.letters
                .iter()
                .map(|letters| parse_column_letters(letters))
        };
        let (Some(min_col), Some(max_col)) = (cols().min(), cols().max()) else {
            return Some(0);
        };
        Some((self.max_row - self.min_row + 1) * (max_col - min_col + 1))
    }
}

impl TagScanner for &mut XlsxFastScanner {
    fn get_pattern(&self) -> &'static Regex {
        &XLSX_FAST_TAG
    }

    fn on_tag(&mut self, captures: &Captures) -> Result<()> {
        let (Some(letters), Some(digits)) = (captures.get(1), captures.get(2)) else {
            self.is_exact = false;
            return Ok(());
        };
        let row = parse_digits(digits.as_str(), 7)?;
        self.min_row = self.min_row.min(row);
        self.max_row = self.max_row.max(row);
        if !self.letters.contains(letters.as_str()) {
            self.letters.insert(letters.as_str().to_string());
        }
        Ok(())
    }
}

trait XmlVisitor {
    fn on_start(&mut self, name: &str, attrs: &str, is_empty: bool) -> Result<()>;
    fn on_end(&mut self, _name: &str) -> Result<()> {
        Ok(())
    }
}

/// Reads every tag of a well-nested document, and fails on any other.
struct XmlScanner<'a, V> {
    visitor: &'a mut V,
    // The open tags' names one after another, and where each starts
    names: String,
    starts: Vec<usize>,
}

impl<'a, V: XmlVisitor> XmlScanner<'a, V> {
    fn new(visitor: &'a mut V) -> Self {
        Self {
            visitor,
            names: String::new(),
            starts: Vec::new(),
        }
    }
}

impl<V: XmlVisitor> TagScanner for XmlScanner<'_, V> {
    fn get_pattern(&self) -> &'static Regex {
        &TOKEN
    }

    fn on_tag(&mut self, captures: &Captures) -> Result<()> {
        let Some(name) = captures.get(2).map(|name| name.as_str()) else {
            return match captures.get(5) {
                Some(_) => Err(create_malformed_error()),
                None => Ok(()),
            };
        };
        let attrs = &captures[3];
        let is_empty = !captures[4].is_empty();

        if !captures[1].is_empty() {
            let start = self.starts.pop().ok_or_else(create_malformed_error)?;
            if !attrs.is_empty() || is_empty || &self.names[start..] != name {
                return Err(create_malformed_error());
            }
            self.names.truncate(start);
            return self.visitor.on_end(name);
        }

        self.visitor.on_start(name, attrs, is_empty)?;
        if is_empty {
            return self.visitor.on_end(name);
        }
        self.starts.push(self.names.len());
        self.names.push_str(name);
        if self.starts.len() > MAX_DEPTH {
            return Err(create_malformed_error());
        }
        Ok(())
    }

    fn finish(&mut self) -> Result<()> {
        if self.starts.is_empty() {
            Ok(())
        } else {
            Err(create_malformed_error())
        }
    }
}

struct RelationshipReader {
    folder: String,
    targets: Vec<String>,
}

impl XmlVisitor for RelationshipReader {
    fn on_start(&mut self, name: &str, attrs: &str, _is_empty: bool) -> Result<()> {
        if get_local_name(name) != "Relationship" {
            return Ok(());
        }
        let attributes = read_attributes(attrs)?;
        if attributes
            .get("Type")
            .copied()
            .is_some_and(|kind| kind.ends_with("sheet"))
        {
            let target = attributes.get("Target").copied().unwrap_or_default();
            self.targets
                .push(normalize_name(&match target.strip_prefix('/') {
                    Some(target) => target.to_string(),
                    None => format!("{}{target}", self.folder),
                }));
        }
        Ok(())
    }
}

/// calamine's own state: a row without a number keeps the count of the rows closed so far, and
/// a cell without a reference follows the last column, in the row the row tag set.
struct XlsxScanner {
    bounds: Bounds,
    is_data: bool,
    is_done: bool,
    is_cell: bool,
    row: i128,
    col: i128,
}

impl XlsxScanner {
    fn new(offset: i128) -> Self {
        Self {
            bounds: Bounds::new(offset),
            is_data: false,
            is_done: false,
            is_cell: false,
            row: 1,
            col: 1,
        }
    }
}

impl XmlVisitor for XlsxScanner {
    fn on_start(&mut self, name: &str, attrs: &str, is_empty: bool) -> Result<()> {
        let name = get_local_name(name);
        if self.is_done || !matches!(name, "c" | "row" | "sheetData") {
            return Ok(());
        }
        if self.is_cell {
            return Err(create_malformed_error());
        }
        if name == "sheetData" {
            self.is_data = true;
            return Ok(());
        }
        if !self.is_data {
            return Ok(());
        }

        let attributes = read_attributes(attrs)?;
        let reference = attributes.get("r").copied();
        if name == "row" {
            if let Some(reference) = reference {
                self.row = parse_digits(reference, 7)?;
            }
            return Ok(());
        }

        self.is_cell = true;
        let mut row = self.row;
        if let Some(reference) = reference {
            let digits = reference.trim_start_matches(|char: char| char.is_ascii_alphabetic());
            let letters = &reference[..reference.len() - digits.len()];
            if letters.is_empty() || letters.len() > 3 {
                return Err(create_malformed_error());
            }
            self.col = parse_column_letters(letters);
            row = parse_digits(digits, 7)?;
        }
        if is_empty {
            return Ok(());
        }
        self.bounds.add(row, row, self.col, self.col)
    }

    fn on_end(&mut self, name: &str) -> Result<()> {
        if !self.is_data || self.is_done {
            return Ok(());
        }
        match get_local_name(name) {
            "c" => {
                self.is_cell = false;
                self.col += 1;
            }
            "row" => {
                self.row += 1;
                self.col = 1;
            }
            "sheetData" => self.is_done = true,
            _ => {}
        }
        Ok(())
    }
}

struct OdsScanner {
    previous: i128,
    bounds: Bounds,
    is_table: bool,
    is_row: bool,
    is_cell: bool,
    row: i128,
    col: i128,
    read: i128,
    row_repeat: i128,
    row_min_col: i128,
    row_max_col: i128,
}

impl OdsScanner {
    fn new(offset: i128) -> Self {
        Self {
            previous: offset,
            bounds: Bounds::new(offset),
            is_table: false,
            is_row: false,
            is_cell: false,
            row: 0,
            col: 0,
            read: 0,
            row_repeat: 1,
            row_min_col: i128::MAX,
            row_max_col: 0,
        }
    }
}

impl XmlVisitor for OdsScanner {
    fn on_start(&mut self, name: &str, attrs: &str, is_empty: bool) -> Result<()> {
        if name == "table:table" {
            // calamine ends the outer table where the inner one ends
            if self.is_table {
                return Err(create_malformed_error());
            }
            self.is_table = true;
            self.previous += self.bounds.count();
            self.bounds = Bounds::new(self.previous);
            self.row = 0;
            self.read = 0;
        } else if name == "table:table-row" && self.is_table {
            if self.is_row {
                return Err(create_malformed_error());
            }
            self.is_row = true;
            self.row_repeat = read_repeat(attrs, "table:number-rows-repeated")?;
            self.row_min_col = i128::MAX;
            self.row_max_col = 0;
            self.col = 0;
        } else if get_is_ods_cell(name) && self.is_row {
            if self.is_cell {
                return Err(create_malformed_error());
            }
            self.is_cell = true;
            let start = self.col + 1;
            self.col += read_repeat(attrs, "table:number-columns-repeated")?;
            if !is_empty || get_has_ods_value(attrs)? {
                self.row_min_col = self.row_min_col.min(start);
                self.row_max_col = self.row_max_col.max(self.col);
            }
        }
        Ok(())
    }

    fn on_end(&mut self, name: &str) -> Result<()> {
        if name == "table:table" {
            self.is_table = false;
        } else if get_is_ods_cell(name) {
            self.is_cell = false;
        } else if name == "table:table-row" && self.is_row {
            self.is_row = false;
            if self.row_max_col > 0 {
                // calamine holds every row from its first column before it trims the range
                self.read += self.row_max_col;
                if self.previous + self.read > MAX_SHEET_CELLS {
                    return Err(create_size_error());
                }
                self.bounds.add(
                    self.row + 1,
                    self.row + self.row_repeat,
                    self.row_min_col,
                    self.row_max_col,
                )?;
            }
            self.row += self.row_repeat;
        }
        Ok(())
    }
}

fn get_is_ods_cell(name: &str) -> bool {
    matches!(name, "table:table-cell" | "table:covered-table-cell")
}

fn get_has_ods_value(attrs: &str) -> Result<bool> {
    if !attrs.contains("value") && !attrs.contains("formula") {
        return Ok(false);
    }
    Ok(read_attributes(attrs)?.keys().any(|name| {
        ["value", "value-type", "formula"]
            .iter()
            .any(|suffix| name.ends_with(suffix))
    }))
}

fn get_local_name(name: &str) -> &str {
    name.split_once(':').map_or(name, |(_, local)| local)
}

fn read_attributes(attrs: &str) -> Result<BTreeMap<&str, &str>> {
    let mut attributes = BTreeMap::new();
    for captures in ATTRIBUTE.captures_iter(attrs) {
        let (_, [name, value]) = captures.extract();
        if attributes
            .insert(name, &value[1..value.len() - 1])
            .is_some()
        {
            return Err(create_malformed_error());
        }
    }
    Ok(attributes)
}

fn read_repeat(attrs: &str, name: &str) -> Result<i128> {
    if !attrs.contains(name) {
        return Ok(1);
    }
    let attributes = read_attributes(attrs)?;
    match attributes
        .get(name)
        .copied()
        .map_or(Ok(1), |value| parse_digits(value, 10))?
    {
        0 => Err(create_malformed_error()),
        repeat => Ok(repeat),
    }
}

fn parse_digits(value: &str, max_length: usize) -> Result<i128> {
    if value.len() > max_length || !value.bytes().all(|byte| byte.is_ascii_digit()) {
        return Err(create_malformed_error());
    }
    value.parse().map_err(|_| create_malformed_error())
}

fn parse_column_letters(letters: &str) -> i128 {
    letters
        .to_ascii_uppercase()
        .bytes()
        .fold(0, |col, letter| col * 26 + letter as i128 - 64)
}
