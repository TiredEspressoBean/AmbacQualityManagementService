/** Page size for a catalogue read whole: users, groups, companies, part types,
 *  processes, defect and document types, 3D models, measurement and training
 *  definitions. Every list endpoint is paged (LimitOffsetPagination, 25 a page, no
 *  max_limit), so a picker or lookup fetched without a limit offered only the first 25
 *  — the 26th user could never be chosen (audit 2026-12-03). A shop's catalogue runs
 *  to hundreds at most; a paged list page passes its own limit and offset, which win. */
export const CATALOG_LIMIT = 1000;
