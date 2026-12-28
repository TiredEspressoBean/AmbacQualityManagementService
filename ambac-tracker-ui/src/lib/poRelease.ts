/**
 * A scheduled delivery on a PO line is PO + line + release (blank = release 1). Wherever
 * a PO and line are shown, the release follows them — through this, so it reads the same
 * everywhere.
 */
export function releaseSuffix(release: string | null | undefined): string {
    const r = (release ?? "").trim();
    return r && r !== "1" ? ` · release ${r}` : "";
}
