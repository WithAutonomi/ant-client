# ADR-0009: Static websites from manifests

- **Status:** Proposed
- **Date:** 2026-12-09
- **Decision owners:** Mick
- **Reviewers:** <pending>
- **Supersedes:** none
- **Superseded by:** none
- **Related:** ADR-0006 (file manifests and links; its Deferred item
  "Publishing manifests to the network"); ADR-0004 (public file identity is
  the DataMap address)

## Context

A manifest (ADR-0006) describes a set of files, each with a path and a way to
fetch it. A static website is exactly that: an `index.html` with stylesheets,
images, fonts and further pages beside it, which link to each other by
relative path. Nothing in Autonomi lets someone visit such a site by looking
up one address.

ADR-0006 keeps manifests off the network and makes `ant://<address>` always a
plain file. It defers publishing manifests for three reasons. An address
cannot say what it points at, so a reader learns only by fetching. Any file
may legitimately contain manifest bytes. Resolving untrusted addresses
automatically needs limits of its own. It asks a later ADR to define how
intent is conveyed and what is fetched before deciding. This is that ADR, for
one use: a website.

Pointers are out of scope. A website at a content address never changes; a
stable name for the latest version of a site is a pointer to that address,
which a later decision can follow.

## Decision Drivers

- Visiting a site is looking up one address, with no other input.
- The creator decides that a manifest is a website. A reader never guesses
  from file names or content.
- A reader can decide what an address is from a bounded amount of data, and
  reads no more than the first bytes of an ordinary file to do so.
- The `.ant` format keeps its version, its bytes for existing manifests, and
  its rules. Older readers keep reading website manifests as ordinary ones.
- Pages from the network run no code with the reader's privileges.

## Considered Options

1. **A website flag in the manifest, the manifest uploaded as an ordinary
   public file (chosen).** The intent travels inside the bytes the creator
   signs off on, and the address stays an ordinary file address.
2. **A distinct link form, such as `ant://site/<address>`.** The intent
   travels in the link instead. Rejected: a site's address could not be
   shared as an ordinary address, the same bytes would open differently
   depending on how they were linked, and the manifest itself would still
   need to say which entry is the index.
3. **Detecting a site from its files, such as an `index.html` entry.**
   Rejected: every manifest that happens to contain an `index.html`, such as
   a backup of a web project, would open as a site. Intent must be stated.
4. **A new record type on the network.** Rejected: a site is a set of files,
   which a manifest already describes, and a new record type changes the
   network for something a format field can say.

## Decision

### The `website` field

`Manifest` gains one optional field, written between `torrent` and `entries`:

```text
website: { index: String }    // optional; omitted when absent
```

- `index` is the effective name of an entry of the same manifest: the page
  served at the site's root, conventionally `index.html`. An encoder refuses
  an index that names no entry (`MissingWebsiteIndex`), and so does a
  decoder, since such a site could only fail once opened.
- The index's final component is also the page a reader serves for a
  directory, so `docs/` serves `docs/index.html`.
- As ADR-0006 allows within format version 1, the field is optional, absent
  by default and omitted when absent, so every existing manifest keeps its
  bytes and an older reader ignores it. The structure check refuses a
  positional (array) encoding of it, as for every struct.
- A website manifest encodes to at most `MAX_WEBSITE_MANIFEST_BYTES`
  (16 MiB), below the 64 MiB limit of other manifests. At about 300 bytes
  for an entry that embeds a small file's DataMap, that is about 50,000
  files. A reader decides from the whole manifest whether an address is a
  site before it shows anything, so the limit bounds what it reads.
- A build that stops before every file is uploaded leaves the field out: a
  partial site is kept as the files it has. A history record repaired under
  later rules (ADR-0006) drops the field when its index lost its name.

The golden encoding of `{website: {index: "a"}, entries: [Public a]}` is
pinned in `ant-core/src/data/manifest/mod.rs` and in the browser SDK's tests.

### Publishing a site

A site is published by uploading its `.ant` file as an ordinary public file:

```text
ant manifest create ./site --website [INDEX] --public
ant file upload site.ant --public
```

`--website` takes the index, `index.html` by default. The upload's address
is the site's address. No new upload path exists: the manifest is a file
like any other, stored and paid for as one.

Publishing a site makes every file it lists readable by anyone, whether its
entries are public addresses or embedded DataMaps: the manifest is the key to
its embedded files. Uploading the files with `--public` makes that plain.

### Resolution: what an address is

A reader shown `ant://<address>` as a page to open does this, in order:

1. Open the file at the address and read its first four bytes.
2. Unless they are the manifest magic, and the file is at most
   `MAX_WEBSITE_MANIFEST_BYTES`, it is a file. Nothing more is read to
   decide; those bytes are the ones showing the file reads first anyway.
3. Read the whole file and decode it with the ADR-0006 decoder. If it does
   not decode, or has no `website`, it is a file.
4. Otherwise it is a website, opened at its root.

Only the address's own file is resolved. An entry that is itself a website
manifest is served as a file; nothing is followed further. A reader asked to
download the address, or embedding it as a resource such as an image,
treats it as the file it is. `ant file download` and every other native
command keep writing an address's bytes as a file, so ADR-0006's rule that a
file link never resolves to a manifest stays true for them.

### Paths inside a site

`ant://<address>/<path>` names the entry `<path>` of the website at
`<address>`. The path is `/`-separated, percent-encoded as in a URL, and
compared with entry names exactly. A reader resolves it as a web server
would:

| Path               | Serves                                                    |
|--------------------|-----------------------------------------------------------|
| empty (the root)   | the index; or, when the index is in a directory, a redirect to that directory |
| ends in `/`        | that directory's page named like the index, if listed     |
| an entry's name    | that entry                                                 |
| a directory's name | a redirect to the name with `/` added                     |
| anything else      | not found                                                  |

ADR-0006 reserves paths on a file link for a later decision. This decision
uses them for websites. Native link parsing keeps refusing them until a
native tool serves sites.

### Rendering in a browser

A browser presents site pages with these guarantees, whatever its
architecture:

- Pages run no script and load nothing from outside the site and other
  Autonomi content. A page may link to other origins, and following such a
  link sends no referrer.
- Root-relative references (`/style.css`) resolve inside the site.
- `ant://` links in a page open the named file or site.

The Chromium extension serves each site under its own path of the extension
origin and enforces the first rule with a Content Security Policy that
allows no script, plugin, form or worker, and frames only Autonomi content,
which it serves sandboxed or under the same policy. Running a site's scripts
needs an origin per site, which an extension cannot create. That, and so
web applications, is deferred.

## Consequences

### Positive

- One address opens a whole site, with relative links, stylesheets, fonts,
  images and media, served by any reader that implements resolution.
- Intent is explicit and travels with the bytes; no guessing.
- No format version change. Existing manifests and links keep their bytes,
  and older readers read website manifests as file sets.
- No new network record or upload path.

### Negative / Trade-offs

- Every page opened by address costs a reader one extra read of the file's
  first bytes, already part of showing the file.
- A site's files are public once it is published, whatever the visibility of
  their uploads.
- A site that relies on JavaScript does not work. Static sites only.
- A site at a content address cannot be updated; a new version has a new
  address until pointers are followed.

### Neutral / Operational

- The format's normative schema is still ADR-0006's, plus this field.
- The browser SDK exposes the field as `Manifest.website` and
  `ManifestInput.website`.

## Validation

- Unit tests: the golden encoding, round trips, the index check on encode
  and decode, the refused positional form, the size limit, journal and
  history behaviour for partial sites, and the builder's size budget.
- End-to-end (`ant-core/tests/e2e_manifest.rs`): a site build refuses a
  missing index before paying, and a complete one records the field.
- Browser SDK: the same golden bytes decode and are produced by
  `createManifest`; an unknown website field and a missing index are refused.
- The Chromium extension opens a site uploaded to a local devnet by its
  address: relative and root-relative links, directory indexes, an `ant://`
  link, and no script execution.
- Review trigger: running site scripts, following pointers to sites, a
  native tool that serves sites, or any change to resolution or the limit.

## Deferred

- **Web applications.** Scripts need an origin per site that cannot reach
  the reader's privileges, for example a local gateway serving each site at
  its own host. A later ADR.
- **Following pointers.** A stable address for the latest version of a site.
- **Custom not-found pages and redirects.** Optional fields of `website`
  when needed.

## Notes for AI-assisted work

AI tools may help draft this ADR, but **must not mark it Accepted without
human review**. Accepted ADRs are immutable: create a new superseding ADR
rather than editing an Accepted ADR.
