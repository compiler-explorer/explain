/**
 * Spike B prototype: client-side assembly reduction before the explain POST.
 *
 * Mirrors the real frontend types from
 *   compiler-explorer/types/asmresult/asmresult.interfaces.ts
 * so this can be lifted into static/panes/explain-view-utils.ts with minimal change.
 *
 * Two independent reductions are offered:
 *   1. stripExplainNoise()      — transparent, semantics-preserving (safe to ship)
 *   2. filterAssemblyForExplain() — relevance filter around a selected source line
 *                                   (CHANGES what gets explained — product decision)
 *
 * See SPIKE_ASYNC_CLIENT.md "Spike B" for the latency reasoning. The headline:
 * input size is NOT the latency bottleneck (decode-dominated, ~55 tok/s). These
 * reductions only move latency insofar as they shrink the *output* the model
 * produces — which (1) does not and (2) does.
 */

// ---- types mirrored from the real frontend ---------------------------------

export interface AsmResultSource {
    file: string | null;
    line: number | null;
    column?: number;
    mainsource?: boolean;
}

export interface AsmResultLabel {
    name: string;
    range: {startCol: number; endCol: number};
}

export interface ParsedAsmResultLine {
    text: string;
    opcodes?: string[];
    address?: number;
    disassembly?: string;
    source?: AsmResultSource | null;
    labels?: AsmResultLabel[];
}

// ---- 1. transparent noise stripping ----------------------------------------

// Assembler directives that carry no semantics a reader needs explained.
// NOTE: with CE's default filters (directives:true) these are ALREADY gone
// before the frontend ever sees the asm. This only bites when the user has
// turned the Directives filter OFF.
const NOISE_DIRECTIVE =
    /^\s*\.(cfi_\w+|loc\b|file\b|size\b|type\b|ident\b|section\b|align\b|p2align\b|globl\b|local\b|weak\b|hidden\b|string\b|byte\b|long\b|quad\b|zero\b|asci[iz]\b)/;

// Blank / pure-whitespace lines and standalone comment lines.
const BLANK_OR_COMMENT = /^\s*(#|;|\/\/|$)/;

/**
 * Remove lines that are pure noise to a human reader. Semantics-preserving:
 * the model is asked to explain the same code, just without scaffolding.
 */
export function stripExplainNoise(asm: ParsedAsmResultLine[]): ParsedAsmResultLine[] {
    return asm.filter(line => {
        const t = line.text ?? '';
        if (NOISE_DIRECTIVE.test(t)) return false;
        if (BLANK_OR_COMMENT.test(t)) return false;
        return true;
    });
}

// ---- 2. relevance filter around a selected source line ----------------------

export interface RelevanceOptions {
    /** asm lines to keep on either side of a matched block, for context. */
    contextLines?: number;
    /** if nothing maps to the selected line, fall back to returning everything. */
    fallbackToAll?: boolean;
}

/**
 * Keep only the assembly relevant to a selected *source* line, plus the
 * enclosing label/function scaffolding and a little context. Relies on the
 * source->asm mapping that already drives line highlighting
 * (compiler.ts onPanesLinkLine: asmLine.source.line === lineNumber).
 *
 * Returns the FULL asm unchanged when selectedLine is null/unmapped (so the
 * "explain everything" behaviour is preserved unless a line is actively chosen).
 */
export function filterAssemblyForExplain(
    asm: ParsedAsmResultLine[],
    selectedLine: number | null,
    opts: RelevanceOptions = {},
): ParsedAsmResultLine[] {
    const {contextLines = 2, fallbackToAll = true} = opts;
    if (selectedLine == null) return asm;

    const keep = new Array<boolean>(asm.length).fill(false);
    let anyMatch = false;

    for (let i = 0; i < asm.length; i++) {
        if (asm[i].source?.line === selectedLine) {
            anyMatch = true;
            for (let j = Math.max(0, i - contextLines); j <= Math.min(asm.length - 1, i + contextLines); j++) {
                keep[j] = true;
            }
        }
    }

    if (!anyMatch) return fallbackToAll ? asm : [];

    // Always keep label-definition lines (function boundaries) so the model has
    // scaffolding. A label line is a labels[] entry whose text ends in ':'.
    for (let i = 0; i < asm.length; i++) {
        const t = asm[i].text ?? '';
        if (/^[\w$.@]+:\s*$/.test(t)) keep[i] = true;
    }

    // Collapse runs of dropped lines into a single omission marker so the model
    // knows code was removed (matches the server's isOmissionMarker convention).
    const out: ParsedAsmResultLine[] = [];
    let dropped = 0;
    for (let i = 0; i < asm.length; i++) {
        if (keep[i]) {
            if (dropped > 0) {
                out.push({text: `    ; ... ${dropped} line(s) omitted ...`});
                dropped = 0;
            }
            out.push(asm[i]);
        } else {
            dropped++;
        }
    }
    if (dropped > 0) out.push({text: `    ; ... ${dropped} line(s) omitted ...`});
    return out;
}

// ---- crude token estimate (for the spike's reduction numbers) --------------

/** ~3.5 chars/token is a reasonable rule of thumb for asm + JSON envelope. */
export function estimateTokens(asm: ParsedAsmResultLine[]): number {
    const json = JSON.stringify(asm);
    return Math.round(json.length / 3.5);
}
