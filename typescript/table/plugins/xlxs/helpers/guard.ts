import { stat } from "node:fs/promises"
import type { ZipEntry } from "./zip.ts"
import { readZipEntries, readZipEntry } from "./zip.ts"

export const MAX_SHEET_CELLS = 50_000_000

/**
 * Throws when the workbook's sheets span more cells than a load can hold. calamine
 * allocates every cell between the first and the last used one before returning,
 * so a tiny file naming a far cell would abort the process.
 */
export async function assertSheetSize(path: string) {
  const { size, mtimeMs } = await stat(path)
  const key = `${path}\0${size}\0${mtimeMs}`
  if (CHECKED.has(key)) return

  // Not a zip archive: calamine then reads it as xls, which caps a sheet's size
  const entries = await readZipEntries(path)
  if (entries) await assertArchiveSize(path, entries)

  CHECKED.add(key)
  for (const old of CHECKED) {
    if (CHECKED.size <= MAX_CHECKED) break
    CHECKED.delete(old)
  }
}

const CHECKED = new Set<string>()
const MAX_CHECKED = 64
const XLSX_SHEET = /^xl\/worksheets\/[^/]+\.xml$/
const RELATIONSHIPS = /^((?:.*\/)?)_rels\/[^/]*\.rels$/s
const MAX_REST_LENGTH = 1 << 24
const MAX_DEPTH = 10_000

// A tag here holds no "<", even quoted, so nothing can hide the tag after it. A "<" that opens
// none of these is the last group, and fails the file: it is what makes a missed tag impossible
const SPACE = "[ \\t\\r\\n]"
const NAME = `[^ \\t\\r\\n<>"'/=]`
const VALUE = `(?:"[^"<]*"|'[^'<]*')`
const TOKEN = new RegExp(
  "<!--[^]*?-->|<!\\[CDATA\\[[^]*?\\]\\]>|<\\?[^?>][^]*?\\?>" +
    `|<(\\/?)([^ \\t\\r\\n<>"'/=!?]${NAME}*)` +
    `((?:${SPACE}+${NAME}+${SPACE}*=${SPACE}*${VALUE})*)${SPACE}*(\\/?)>|(<)`,
  "g",
)
const ATTRIBUTE = new RegExp(`(${NAME}+)${SPACE}*=${SPACE}*(${VALUE})`, "g")
const XLSX_FAST_TAG = new RegExp(
  `<(?:[^ \\t\\r\\n<>:]*:)?c(?=[ \\t\\r\\n/>])` +
    `(?:${SPACE}+r="([A-Za-z]{1,3})([0-9]{1,7})"` +
    `(?:${SPACE}+(?:s|t|cm|vm|ph)="[^"<]*")*${SPACE}*\\/?>)?`,
  "g",
)

type CheckCells = (cells: number) => void
type Scanner = {
  push: (text: string, isFinal: boolean) => void
  finish: () => number | undefined
}

async function assertArchiveSize(path: string, entries: ZipEntry[]) {
  const byName = new Map<string, ZipEntry>()
  for (const entry of entries) {
    const name = normalizeName(entry.name)
    if (byName.has(name)) throw new Error("Spreadsheet archive has duplicate entries")
    byName.set(name, entry)
  }

  if (byName.has("xl/workbook.bin")) {
    throw new Error("Spreadsheet format xlsb is not supported")
  }

  // calamine opens the sheets the workbook's relationships name, wherever they live, and
  // finds the workbook itself through `_rels/.rels`, so any part may be the workbook
  const sheets = new Set<ZipEntry>()
  for (const [name, entry] of byName) {
    if (XLSX_SHEET.test(name)) sheets.add(entry)
    if (!name.endsWith(".rels")) continue
    // A backslash in the workbook's own name is a slash here, so its folder is unknown
    const folder = RELATIONSHIPS.exec(name)?.[1]
    if (folder === undefined || `/${folder}`.includes("/_rels/")) {
      throw new Error("Spreadsheet archive has an ambiguous relationships name")
    }
    for (const target of await readSheetTargets(path, entry, folder)) {
      const sheet = byName.get(target)
      if (!sheet) throw new Error("Spreadsheet archive misses a sheet it names")
      sheets.add(sheet)
    }
  }

  let total = 0
  const checkCells = (cells: number) => {
    if (total + cells > MAX_SHEET_CELLS) {
      throw new Error(
        `Sheet is too large to load: it spans more than ${MAX_SHEET_CELLS} cells`,
      )
    }
  }

  for (const sheet of sheets) {
    let cells = await scanZipEntry(path, sheet, createXlsxFastScanner())
    if (cells === undefined || total + cells > MAX_SHEET_CELLS) {
      cells = await scanZipEntry(path, sheet, createXlsxScanner(checkCells))
    }
    total += cells ?? 0
  }

  const content = byName.get("content.xml")
  if (content) await scanZipEntry(path, content, createOdsScanner(checkCells))
}

// calamine looks a part up without regard to case or to the kind of slash
function normalizeName(name: string) {
  return name.replaceAll("\\", "/").toLowerCase()
}

async function readSheetTargets(path: string, entry: ZipEntry, folder: string) {
  const targets: string[] = []
  const push = createXmlReader((name, attrs) => {
    if (getLocalName(name) !== "Relationship") return
    const attributes = readAttributes(attrs)
    if (!attributes.get("Type")?.endsWith("sheet")) return
    const target = attributes.get("Target") ?? ""
    targets.push(
      normalizeName(target.startsWith("/") ? target.slice(1) : folder + target),
    )
  })

  await scanZipEntry(path, entry, { push, finish: () => undefined })
  return targets
}

async function scanZipEntry(path: string, entry: ZipEntry, scanner: Scanner) {
  const decoder = new TextDecoder()
  for await (const chunk of readZipEntry(path, entry)) {
    // Neither is legal in XML: they mark UTF-16, which calamine cannot read, and
    // ISO-2022-JP, whose escapes could hide a tag
    if (chunk.includes(0x00) || chunk.includes(0x1b)) throw createMalformedError()
    scanner.push(decoder.decode(chunk, { stream: true }), false)
  }
  scanner.push(decoder.decode(), true)

  return scanner.finish()
}

function createMalformedError() {
  return new Error("Spreadsheet markup is malformed")
}

// Writers put r="A1" first on every cell, so the used range comes from a single regex.
// It counts empty cells too, an upper bound: on no answer the exact scan runs
function createXlsxFastScanner(): Scanner {
  const columns = new Set<string>()
  let isExact = true
  let minRow = Infinity
  let maxRow = 0

  const push = createTagReader(XLSX_FAST_TAG, match => {
    if (!isExact) return
    if (match[1] === undefined) {
      isExact = false
      return
    }
    const row = Number(match[2])
    if (row < minRow) minRow = row
    if (row > maxRow) maxRow = row
    columns.add(match[1])
  })

  const finish = () => {
    if (!isExact) return undefined
    if (!columns.size) return 0
    const cols = Array.from(columns, parseColumnLetters)
    return (maxRow - minRow + 1) * (Math.max(...cols) - Math.min(...cols) + 1)
  }

  return { push, finish }
}

// calamine's own state: a row without a number keeps the count of the rows closed so far, and a
// cell without a reference follows the last column, in the row the row tag set
function createXlsxScanner(checkCells: CheckCells): Scanner {
  const bounds = createBounds(checkCells)
  let isData = false
  let isDone = false
  let isCell = false
  let row = 1
  let col = 1

  const onStart = (name: string, attrs: string, isEmpty: boolean) => {
    const local = getLocalName(name)
    if (isDone || (local !== "c" && local !== "row" && local !== "sheetData")) return
    if (isCell) throw createMalformedError()
    if (local === "sheetData") {
      isData = true
      return
    }
    if (!isData) return

    const reference = readAttributes(attrs).get("r")
    if (local === "row") {
      if (reference !== undefined) row = parseDigits(/^[0-9]{1,7}$/, reference)
      return
    }

    isCell = true
    let cellRow = row
    if (reference !== undefined) {
      const match = /^([A-Za-z]{1,3})([0-9]{1,7})$/.exec(reference)
      if (!match) throw createMalformedError()
      col = parseColumnLetters(match[1] ?? "")
      cellRow = Number(match[2])
    }
    if (!isEmpty) bounds.add(cellRow, cellRow, col, col)
  }

  const onEnd = (name: string) => {
    if (!isData || isDone) return
    const local = getLocalName(name)
    if (local === "c") {
      isCell = false
      col += 1
    } else if (local === "row") {
      row += 1
      col = 1
    } else if (local === "sheetData") {
      isDone = true
    }
  }

  return { push: createXmlReader(onStart, onEnd), finish: bounds.count }
}

function createOdsScanner(checkCells: CheckCells): Scanner {
  let previous = 0
  let bounds = createBounds(checkCells)
  let isTable = false
  let isRow = false
  let isCell = false
  let row = 0
  let col = 0
  let read = 0
  let rowRepeat = 1
  let rowMinCol = Infinity
  let rowMaxCol = 0

  const onStart = (name: string, attrs: string, isEmpty: boolean) => {
    if (name === "table:table") {
      // calamine ends the outer table where the inner one ends
      if (isTable) throw createMalformedError()
      isTable = true
      previous += bounds.count()
      bounds = createBounds(cells => checkCells(previous + cells))
      row = 0
      read = 0
    } else if (name === "table:table-row" && isTable) {
      if (isRow) throw createMalformedError()
      isRow = true
      rowRepeat = readRepeat(attrs, "table:number-rows-repeated")
      rowMinCol = Infinity
      rowMaxCol = 0
      col = 0
    } else if (getIsOdsCell(name) && isRow) {
      if (isCell) throw createMalformedError()
      isCell = true
      const start = col + 1
      col += readRepeat(attrs, "table:number-columns-repeated")
      if (!isEmpty || getHasOdsValue(attrs)) {
        rowMinCol = Math.min(rowMinCol, start)
        rowMaxCol = Math.max(rowMaxCol, col)
      }
    }
  }

  const onEnd = (name: string) => {
    if (name === "table:table") {
      isTable = false
    } else if (getIsOdsCell(name)) {
      isCell = false
    } else if (name === "table:table-row" && isRow) {
      isRow = false
      if (rowMaxCol) {
        // calamine holds every row from its first column before it trims the range
        read += rowMaxCol
        checkCells(previous + read)
        bounds.add(row + 1, row + rowRepeat, rowMinCol, rowMaxCol)
      }
      row += rowRepeat
    }
  }

  return {
    push: createXmlReader(onStart, onEnd),
    finish: () => previous + bounds.count(),
  }
}

function getIsOdsCell(name: string) {
  return name === "table:table-cell" || name === "table:covered-table-cell"
}

function getHasOdsValue(attrs: string) {
  if (!attrs.includes("value") && !attrs.includes("formula")) return false
  return Array.from(readAttributes(attrs).keys()).some(name =>
    /(?:value|value-type|formula)$/.test(name),
  )
}

function createBounds(checkCells: CheckCells) {
  let minRow = Infinity
  let maxRow = 0
  let minCol = Infinity
  let maxCol = 0

  const count = () => (maxRow ? (maxRow - minRow + 1) * (maxCol - minCol + 1) : 0)

  const add = (fromRow: number, toRow: number, fromCol: number, toCol: number) => {
    if (fromRow >= minRow && toRow <= maxRow && fromCol >= minCol && toCol <= maxCol)
      return
    minRow = Math.min(minRow, fromRow)
    maxRow = Math.max(maxRow, toRow)
    minCol = Math.min(minCol, fromCol)
    maxCol = Math.max(maxCol, toCol)
    checkCells(count())
  }

  return { add, count }
}

/**
 * Reads every tag of a well-nested document, and throws on any other.
 */
function createXmlReader(
  onStart: (name: string, attrs: string, isEmpty: boolean) => void,
  onEnd: (name: string) => void = () => {},
) {
  const stack: string[] = []

  const read = createTagReader(TOKEN, match => {
    const [, closing, name, attrs = "", empty] = match
    if (name === undefined) {
      if (match[5]) throw createMalformedError()
      return
    }
    if (closing) {
      if (attrs || empty || stack.pop() !== name) throw createMalformedError()
      onEnd(name)
      return
    }

    onStart(name, attrs, empty === "/")
    if (empty) onEnd(name)
    else if (stack.push(name) > MAX_DEPTH) throw createMalformedError()
  })

  return (text: string, isFinal: boolean) => {
    read(text, isFinal)
    if (isFinal && stack.length) throw createMalformedError()
  }
}

function createTagReader(pattern: RegExp, onTag: (match: RegExpExecArray) => void) {
  let rest = ""

  return (text: string, isFinal: boolean) => {
    const data = rest + text

    // A tag cannot hold "<", so only the text from the last one can be incomplete, or a
    // comment, CDATA section or instruction, which can hold it
    let cut = isFinal ? data.length : Math.max(data.lastIndexOf("<"), 0)
    const input = data.slice(0, cut)
    pattern.lastIndex = 0
    for (let match = pattern.exec(input); match; match = pattern.exec(input)) {
      if (
        match[5] &&
        !isFinal &&
        /^<(?:!--|!\[CDATA\[|\?)/.test(input.slice(match.index, match.index + 9))
      ) {
        cut = match.index
        break
      }
      onTag(match)
    }

    rest = data.slice(cut)
    if (rest.length > MAX_REST_LENGTH) throw createMalformedError()
  }
}

function getLocalName(name: string) {
  const colon = name.indexOf(":")
  return colon === -1 ? name : name.slice(colon + 1)
}

function readAttributes(attrs: string) {
  const attributes = new Map<string, string>()
  if (!attrs) return attributes
  for (const [, name = "", value = ""] of attrs.matchAll(ATTRIBUTE)) {
    if (attributes.has(name)) throw createMalformedError()
    attributes.set(name, value.slice(1, -1))
  }
  return attributes
}

function readRepeat(attrs: string, name: string) {
  if (!attrs.includes(name)) return 1
  const value = readAttributes(attrs).get(name)
  const repeat = value === undefined ? 1 : parseDigits(/^[0-9]{1,10}$/, value)
  if (!repeat) throw createMalformedError()
  return repeat
}

function parseDigits(pattern: RegExp, value: string) {
  if (!pattern.test(value)) throw createMalformedError()
  return Number(value)
}

function parseColumnLetters(letters: string) {
  let col = 0
  for (const letter of letters.toUpperCase()) col = col * 26 + letter.charCodeAt(0) - 64
  return col
}
