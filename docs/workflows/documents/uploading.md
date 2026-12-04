# Uploading Documents

Add new documents to the uqmes document library.

## Supported File Types

The file extension must be on this list. Anything else is refused on upload.

| Category | Extensions |
|----------|------------|
| **Documents** | PDF, DOC, DOCX, TXT |
| **Spreadsheets** | XLS, XLSX, CSV |
| **Presentations** | PPT, PPTX |
| **Images** | PNG, JPG, JPEG, GIF, WEBP, SVG |
| **3D / CAD** | GLB, GLTF, STEP, STP, STL |
| **Data** | JSON, XML |

PDF is recommended for controlled documents (non-editable, consistent display).

!!! warning "Common formats that are not accepted"
    RTF, BMP, TIFF, DWG, DXF, IGES and ZIP are **refused**. Native CAD drawings
    need exporting — STEP is accepted, IGES is not. Convert anything else to PDF
    before uploading.

## File Size Limits

- **Maximum file size**: 100 MB — the same on the Documents upload form,
  **Create Revision** and a record's **Attach Document**. The upload form's hint
  reads *"PDF, Office, images, CAD and text, up to 100 MB"*; a larger file under
  **Attach Document** is refused with *"File too large — documents can be up to
  100 MB."*
- **Recommended**: Under 5 MB for best performance

For large files, consider:
- Compressing images
- Splitting into multiple documents
- Using external links

!!! note "The limit is fixed"
    The limits are built into the application. They are not settings, and your
    administrator cannot raise or lower them.

## Uploading a New Document

### From Document Library

1. Navigate to **Documents**
2. Click **Upload Document**
3. Drag and drop file, or click to browse
4. Fill in metadata
5. Click **Upload document** (or **Cancel**)

### From Related Record

The edit forms for an order, work order, step, process, part type or part, and
a CAPA's **Documents** tab, carry an uploader titled **Attach Document**:

1. Open the record's edit form (or the CAPA's **Documents** tab)
2. Under **Attach Document**, choose the file and classification
3. Click **Upload**
4. The file is attached to that record

## Document Metadata

### Required Fields

| Field | Description |
|-------|-------------|
| **File** | The file itself |
| **Classification Level** | Who may see the document |

There is no title field. The document's name is taken from the file you upload,
so name the file the way you want it to read in the library.

### Optional Fields

| Field | Description |
|-------|-------------|
| **Document Type** | Category — also decides whether approval is required |
| **Link To** | Records to attach the document to |
| **AI Readable** | Whether the document may be used by AI features |

!!! note "Dates are not yours to set"
    Effective date, review date, obsolete date and retention date are all
    read-only. Effective, review and retention dates are set when the document
    is released, from the document type's review and retention periods; the
    obsolete date is set when it is marked obsolete.

### Classification Levels

| Level | Who can see it |
|-------|----------------|
| **Public** | Everyone, including customers |
| **Internal** | All staff |
| **Confidential** | All staff |
| **Restricted** | All staff |
| **Secret** | Tenant Admin and Document Controller only |

Classification is a tier, not a per-document access list — you cannot name
individual users or groups on a document. Confidential and Restricted separate
staff from customers and auditors; every internal role holds both. **Secret** is
the only tier that keeps a document from most of the shop, and only someone who
can view Secret documents can choose it (*"You can't classify a document above
what you can view."*). See [Document Library](library.md) for the detail.

## Uploading Revisions

To upload a new version of an existing document:

1. Open the existing document
2. Click **Create Revision** (not a new upload)
3. Upload the new file
4. Enter revision notes
5. Submit for approval (if controlled)

See [Document Revisions](revisions.md) for details.

## Linking During Upload

Link document to records during upload:

1. In the upload form
2. Find **Link to** section
3. Select record type — Company, Equipment, Order, Part Type, Part, Process,
   Error Type, Inspection Record, Disposition, NCR, CAPA, Step, 3D Model or Work
   Order
4. Search and select the record (an inspection record is found by its number,
   an NCR by its number or what's wrong)
5. Document uploads with links established

You can only link a document to a record you can view: *"You can't link a
document to an NCR you can't view."* An NCR's containment evidence, attached
from its **Containment** card, is filed under the NCR the same way, so it shows
with the NCR's other documents.

## Post-Upload Actions

After upload, you can:

- **Submit for Approval** - Start approval workflow
- **Link to Records** - Connect to orders, parts
- **Edit Metadata** - Update fields

## Upload Validation

The system validates:

- The file extension is on the allowed list
- The file is within the size limit (above)

Validation errors show before upload completes.

## Permissions

| Permission | Allows |
|------------|--------|
| `add_documents` | Upload new documents |
| `add_documenttype` | Create new document types |

## Next Steps

- [Document Revisions](revisions.md) - Version control
- [Document Approval](approval.md) - Approval workflows
- [Document Library](library.md) - Managing documents
