//! Crash-safe progress of a manifest build, kept in the upload history.
//!
//! A build pays for its uploads one file at a time, so it must not lose a
//! paid upload when the process stops before the build ends: a crash, a
//! kill, a power cut or a second Ctrl-C. Before the first upload the builder
//! creates `<id>.ant.partial` in the history directory. As each upload
//! completes it appends the entry and flushes it to disk before the next
//! upload is paid for. When the build ends the journal becomes the ordinary
//! `<id>.ant` record and is removed. Until then, and for good if the build
//! stops without finishing, the history lists it as an unfinished upload,
//! and every entry that reached the disk can be shown, linked, exported and
//! downloaded like any other record.
//!
//! The file is magic bytes, a version byte, and frames: each a little-endian
//! `u32` length, the CRC-32 of the payload, and the payload. The first
//! payload carries the manifest's name, torrent reference and website; every other
//! payload is one entry, msgpack-encoded as in a manifest. Reading stops at
//! the first frame that is incomplete or fails its check, which is where a
//! write was cut short. A later entry with the same effective name replaces
//! an earlier one, so an entry is recorded as soon as its upload completes
//! and again once its reference is final. A journal is read up to its last
//! whole frame, so one still being written reads as the uploads so far.
//!
//! On Unix the journal is readable by its owner only, as a record is, since
//! it holds the DataMaps of private uploads.

use std::collections::HashMap;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};

#[cfg(unix)]
use std::os::unix::fs::OpenOptionsExt;

use serde::{Deserialize, Serialize};

use super::file::write_manifest_file;
use super::history::{
    new_ids, no_free_id, record_path, record_upload, repair_names, RecordState, UploadRecord,
};
use super::output::unless_unflushable;
use super::{
    Manifest, ManifestEntry, ManifestError, TorrentReference, Website, MAX_MANIFEST_BYTES,
};

#[cfg(test)]
use super::history::{list_uploads, load_upload};
#[cfg(test)]
use super::ContentRef;
#[cfg(all(test, unix))]
use std::os::unix::fs::PermissionsExt;

/// Suffix of a journal's file name after its record id.
pub(super) const JOURNAL_SUFFIX: &str = ".ant.partial";
/// Magic bytes that open a journal.
const JOURNAL_MAGIC: [u8; 4] = [0xC1, b'A', b'N', b'J'];
/// The journal layout this client writes and reads.
const JOURNAL_FORMAT_VERSION: u8 = 1;
/// Bytes before the first frame: the magic and the version.
const JOURNAL_HEADER_LEN: usize = JOURNAL_MAGIC.len() + 1;
/// Bytes of a frame's length field, and of its checksum field.
const FRAME_FIELD_LEN: usize = std::mem::size_of::<u32>();
/// Largest journal read. Every entry is recorded at most twice, and each
/// frame's header is small next to an entry, so a journal of any manifest
/// within the limit stays under three times that limit.
const MAX_JOURNAL_BYTES: u64 = 3 * MAX_MANIFEST_BYTES as u64;
/// Permissions of a new journal on Unix: read and write for its owner only.
#[cfg(unix)]
const JOURNAL_MODE: u32 = 0o600;

/// The first frame: what a manifest carries besides its entries.
#[derive(Serialize, Deserialize)]
struct JournalHeader {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    name: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    torrent: Option<TorrentReference>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    website: Option<Website>,
}

/// A running build's journal, held open until the build ends.
pub(super) struct UploadJournal {
    dir: PathBuf,
    id: String,
    path: PathBuf,
    recorded_at: u64,
    label: String,
    file: File,
}

impl UploadJournal {
    /// Start a journal in the history directory `dir` that records the
    /// name, torrent reference and website of `manifest`, under an id made
    /// from `label`, or from the manifest's name when there is no label.
    /// The manifest's entries are not written; append them.
    ///
    /// Holding an id's journal is what claims the id: a record is only ever
    /// written by the holder of its journal. So a record found once the
    /// journal is created was written before, the id is skipped, and no two
    /// writers can take one id.
    pub(super) fn create(
        dir: &Path,
        label: Option<&str>,
        manifest: &Manifest,
    ) -> Result<Self, ManifestError> {
        fs::create_dir_all(dir)?;
        let mut ids = new_ids(label.or(manifest.name.as_deref()));
        while let Some(id) = ids.next() {
            let path = journal_path(dir, &id);
            let mut options = OpenOptions::new();
            options.write(true).create_new(true);
            #[cfg(unix)]
            options.mode(JOURNAL_MODE);
            let file = match options.open(&path) {
                Ok(file) => file,
                Err(e) if e.kind() == io::ErrorKind::AlreadyExists => continue,
                Err(e) => return Err(e.into()),
            };
            let journal = Self {
                dir: dir.to_path_buf(),
                id,
                path,
                recorded_at: ids.recorded_at,
                label: ids.label.clone(),
                file,
            };
            if record_path(dir, &journal.id).exists() {
                let _ = journal.discard();
                continue;
            }
            let mut journal = journal;
            let header = JournalHeader {
                name: manifest.name.clone(),
                torrent: manifest.torrent.clone(),
                website: manifest.website.clone(),
            };
            return match journal.start(&header) {
                Ok(()) => Ok(journal),
                Err(error) => {
                    let _ = journal.discard();
                    Err(error)
                }
            };
        }
        Err(no_free_id(dir))
    }

    /// The record id the build will be recorded under.
    pub(super) fn id(&self) -> &str {
        &self.id
    }

    /// Record `entry` and flush it to disk before returning.
    pub(super) fn append(&mut self, entry: &ManifestEntry) -> Result<(), ManifestError> {
        self.write_frame(entry)?;
        self.flush()
    }

    /// Record every entry, flushing them to disk once at the end.
    pub(super) fn append_all(&mut self, entries: &[ManifestEntry]) -> Result<(), ManifestError> {
        for entry in entries {
            self.write_frame(entry)?;
        }
        self.flush()
    }

    /// Write `manifest` as the build's record and remove the journal.
    pub(super) fn finish(self, manifest: &Manifest) -> Result<UploadRecord, ManifestError> {
        let path = record_path(&self.dir, &self.id);
        let record = match write_manifest_file(&path, manifest, false) {
            Ok(()) => UploadRecord {
                id: self.id.clone(),
                path,
                recorded_at: self.recorded_at,
                label: self.label.clone(),
                manifest: manifest.clone(),
                state: RecordState::Complete,
            },
            // A client that writes records without claiming them first took
            // the id after this journal did.
            Err(ManifestError::Io(e)) if e.kind() == io::ErrorKind::AlreadyExists => {
                record_upload(&self.dir, manifest, Some(&self.label))?
            }
            Err(e) => return Err(e),
        };
        // Remove the journal only once the record's name is on disk, or a
        // power cut could lose both. A journal left beside its record is
        // ignored by listings.
        if sync_directory(&self.dir).is_ok() {
            let _ = self.discard();
        }
        Ok(record)
    }

    /// Remove the journal of a build that recorded nothing worth keeping.
    pub(super) fn discard(self) -> Result<(), ManifestError> {
        let Self { file, path, .. } = self;
        drop(file);
        fs::remove_file(path).map_err(Into::into)
    }

    /// Write the opening and the header frame, and make the journal and its
    /// name durable.
    fn start(&mut self, header: &JournalHeader) -> Result<(), ManifestError> {
        self.file.write_all(&opening())?;
        self.write_frame(header)?;
        self.flush()?;
        sync_directory(&self.dir)
    }

    /// Flush what was written to disk, where the filesystem can.
    fn flush(&mut self) -> Result<(), ManifestError> {
        unless_unflushable(self.file.sync_data()).map_err(Into::into)
    }

    /// Write one frame, not yet flushed to disk.
    fn write_frame<T: Serialize>(&mut self, value: &T) -> Result<(), ManifestError> {
        let payload =
            rmp_serde::to_vec_named(value).map_err(|e| ManifestError::Encode(e.to_string()))?;
        let len = u32::try_from(payload.len())
            .map_err(|_| ManifestError::Encode("journal entry is too large".to_string()))?;
        let mut frame = Vec::with_capacity(2 * FRAME_FIELD_LEN + payload.len());
        frame.extend_from_slice(&len.to_le_bytes());
        frame.extend_from_slice(&crc32fast::hash(&payload).to_le_bytes());
        frame.extend_from_slice(&payload);
        self.file.write_all(&frame).map_err(Into::into)
    }
}

/// The bytes a journal opens with: the magic and the version.
fn opening() -> [u8; JOURNAL_HEADER_LEN] {
    let mut opening = [JOURNAL_FORMAT_VERSION; JOURNAL_HEADER_LEN];
    opening[..JOURNAL_MAGIC.len()].copy_from_slice(&JOURNAL_MAGIC);
    opening
}

/// Where the journal of the record `id` lives in `dir`.
pub(super) fn journal_path(dir: &Path, id: &str) -> PathBuf {
    dir.join(format!("{id}{JOURNAL_SUFFIX}"))
}

/// The manifest a journal holds: every entry that reached the disk.
pub(super) fn read_journal(path: &Path) -> Result<Manifest, ManifestError> {
    let mut file = File::open(path)?;
    let len = file.metadata()?.len();
    if len > MAX_JOURNAL_BYTES {
        return Err(ManifestError::TooLarge {
            len: usize::try_from(len).unwrap_or(usize::MAX),
            max: usize::try_from(MAX_JOURNAL_BYTES).unwrap_or(usize::MAX),
        });
    }
    let mut bytes = Vec::new();
    file.read_to_end(&mut bytes)?;
    parse_journal(&bytes)
}

/// The manifest in a journal's bytes, up to the first frame that is cut
/// short or damaged.
fn parse_journal(bytes: &[u8]) -> Result<Manifest, ManifestError> {
    let not_a_journal = || ManifestError::Decode("not an upload journal".to_string());
    let Some((opening, frames)) = bytes.split_at_checked(JOURNAL_HEADER_LEN) else {
        // Cut short before its opening was whole: it holds nothing yet.
        return if self::opening().starts_with(bytes) {
            Ok(Manifest::default())
        } else {
            Err(not_a_journal())
        };
    };
    if opening[..JOURNAL_MAGIC.len()] != JOURNAL_MAGIC {
        return Err(not_a_journal());
    }
    let version = opening[JOURNAL_MAGIC.len()];
    if version != JOURNAL_FORMAT_VERSION {
        return Err(ManifestError::UnsupportedVersion(version));
    }
    let mut frames = Frames { rest: frames };
    // A journal cut short before its header holds no entries either.
    let header = match frames.next() {
        Some(payload) => rmp_serde::from_slice(payload)
            .map_err(|e| ManifestError::Decode(format!("journal header: {e}")))?,
        None => JournalHeader {
            name: None,
            torrent: None,
            website: None,
        },
    };
    let mut entries: Vec<ManifestEntry> = Vec::new();
    let mut positions: HashMap<String, usize> = HashMap::new();
    for payload in frames {
        // An entry that does not decode was damaged, so nothing after it is
        // trusted either.
        let Ok(entry) = rmp_serde::from_slice::<ManifestEntry>(payload) else {
            break;
        };
        let name = entry.effective_name()?;
        match positions.get(&name) {
            Some(&position) => entries[position] = entry,
            None => {
                positions.insert(name, entries.len());
                entries.push(entry);
            }
        }
    }
    // Repaired, not refused, if a later client tightened the rules.
    repair_names(Manifest {
        name: header.name,
        torrent: header.torrent,
        website: header.website,
        entries,
    })
}

/// The payloads of whole, checked frames, ending at the first that is not.
struct Frames<'a> {
    rest: &'a [u8],
}

impl<'a> Iterator for Frames<'a> {
    type Item = &'a [u8];

    fn next(&mut self) -> Option<&'a [u8]> {
        let frame = self.split_frame();
        if frame.is_none() {
            self.rest = &[];
        }
        frame
    }
}

impl<'a> Frames<'a> {
    fn split_frame(&mut self) -> Option<&'a [u8]> {
        let (len, rest) = self.rest.split_first_chunk::<FRAME_FIELD_LEN>()?;
        let (checksum, rest) = rest.split_first_chunk::<FRAME_FIELD_LEN>()?;
        let len = usize::try_from(u32::from_le_bytes(*len)).ok()?;
        let (payload, rest) = rest.split_at_checked(len)?;
        if crc32fast::hash(payload) != u32::from_le_bytes(*checksum) {
            return None;
        }
        self.rest = rest;
        Some(payload)
    }
}

/// Make a newly created name in `dir` survive a power cut. Windows keeps
/// directory entries durable without being asked.
fn sync_directory(dir: &Path) -> Result<(), ManifestError> {
    #[cfg(unix)]
    unless_unflushable(File::open(dir)?.sync_all())?;
    #[cfg(not(unix))]
    let _ = dir;
    Ok(())
}

#[cfg(test)]
#[allow(clippy::unwrap_used, clippy::expect_used)]
mod tests {
    use super::*;

    fn entry(path: &str, seed: u8) -> ManifestEntry {
        ManifestEntry {
            path: Some(path.into()),
            size: Some(u64::from(seed)),
            sha256: None,
            source: ContentRef::Public {
                address: [seed; 32],
            },
        }
    }

    #[test]
    fn a_journal_is_an_unfinished_record_of_what_reached_the_disk() {
        let dir = tempfile::tempdir().unwrap();
        let mut journal =
            UploadJournal::create(dir.path(), None, &Manifest::new(Some("photos".into()))).unwrap();
        let id = journal.id().to_string();
        journal.append(&entry("a.bin", 1)).unwrap();
        journal.append(&entry("b.bin", 2)).unwrap();
        // The same name again: the final reference replaces the first.
        journal.append(&entry("a.bin", 3)).unwrap();

        // While the build runs, and once it stops without finishing, the
        // record is unfinished and holds every upload so far.
        let running = load_upload(dir.path(), &id).unwrap().unwrap();
        drop(journal);
        let listing = list_uploads(dir.path()).unwrap();
        assert_eq!(listing.records.len(), 1, "{:?}", listing.unreadable);
        let record = &listing.records[0];
        assert_eq!(*record, running);
        assert_eq!(record.id, id);
        assert_eq!(record.state, RecordState::Unfinished);
        assert_eq!(record.manifest.name.as_deref(), Some("photos"));
        assert_eq!(
            record.manifest.entries,
            vec![entry("a.bin", 3), entry("b.bin", 2)]
        );
    }

    #[test]
    fn a_journal_keeps_its_website_once_the_index_is_recorded() {
        let dir = tempfile::tempdir().unwrap();
        let site = Manifest {
            website: Some(Website::new("index.html")),
            ..Manifest::new(Some("site".into()))
        };
        let mut journal = UploadJournal::create(dir.path(), None, &site).unwrap();
        let id = journal.id().to_string();
        journal.append(&entry("style.css", 1)).unwrap();

        // Stopped before the index was uploaded: the files it has are kept,
        // without a website nothing could open.
        let partial = load_upload(dir.path(), &id).unwrap().unwrap();
        assert_eq!(partial.manifest.website, None);
        assert_eq!(partial.manifest.entries, vec![entry("style.css", 1)]);

        journal.append(&entry("index.html", 2)).unwrap();
        let complete = load_upload(dir.path(), &id).unwrap().unwrap();
        assert_eq!(complete.manifest.website, site.website);
    }

    #[test]
    fn a_write_cut_short_keeps_every_entry_before_it() {
        let dir = tempfile::tempdir().unwrap();
        let mut journal = UploadJournal::create(dir.path(), None, &Manifest::default()).unwrap();
        let id = journal.id().to_string();
        journal.append(&entry("a.bin", 1)).unwrap();
        journal.append(&entry("b.bin", 2)).unwrap();
        drop(journal);
        let path = journal_path(dir.path(), &id);
        let full = fs::read(&path).unwrap();

        // Torn in the middle of the last frame.
        fs::write(&path, &full[..full.len() - 3]).unwrap();
        let manifest = read_journal(&path).unwrap();
        assert_eq!(manifest.entries, vec![entry("a.bin", 1)]);

        // Garbage where the last frame was: its checksum fails.
        let mut damaged = full.clone();
        let last = damaged.len() - 1;
        damaged[last] ^= 0xff;
        fs::write(&path, &damaged).unwrap();
        assert_eq!(
            read_journal(&path).unwrap().entries,
            vec![entry("a.bin", 1)]
        );

        // Cut before the header: an unfinished record with nothing in it.
        fs::write(&path, &full[..JOURNAL_HEADER_LEN + 2]).unwrap();
        assert!(read_journal(&path).unwrap().entries.is_empty());

        fs::write(&path, b"something else").unwrap();
        assert!(read_journal(&path).is_err());
    }

    #[cfg(unix)]
    #[test]
    fn a_journal_is_readable_by_its_owner_only() {
        let dir = tempfile::tempdir().unwrap();
        let journal = UploadJournal::create(dir.path(), None, &Manifest::default()).unwrap();
        let mode = fs::metadata(journal_path(dir.path(), journal.id()))
            .unwrap()
            .permissions()
            .mode();
        assert_eq!(mode & 0o777, JOURNAL_MODE);
    }

    #[test]
    fn finishing_writes_the_record_and_removes_the_journal() {
        let dir = tempfile::tempdir().unwrap();
        let mut journal =
            UploadJournal::create(dir.path(), None, &Manifest::new(Some("set".into()))).unwrap();
        let id = journal.id().to_string();
        journal.append(&entry("a.bin", 1)).unwrap();
        let manifest = Manifest {
            name: Some("set".into()),
            torrent: None,
            website: None,
            entries: vec![entry("a.bin", 1)],
        };
        let record = journal.finish(&manifest).unwrap();
        assert_eq!(record.id, id);
        assert_eq!(record.state, RecordState::Complete);
        assert!(!journal_path(dir.path(), &id).exists());
        let loaded = load_upload(dir.path(), &id).unwrap().unwrap();
        assert_eq!(loaded.manifest, manifest);
        assert_eq!(loaded.state, RecordState::Complete);
    }

    #[test]
    fn journals_and_records_never_share_an_id() {
        let dir = tempfile::tempdir().unwrap();
        let journal =
            UploadJournal::create(dir.path(), None, &Manifest::new(Some("same".into()))).unwrap();
        let manifest = Manifest {
            name: Some("same".into()),
            torrent: None,
            website: None,
            entries: vec![entry("a.bin", 1)],
        };
        // A record made in the same second with the same label skips the
        // id the running build holds.
        let record = record_upload(dir.path(), &manifest, None).unwrap();
        assert_ne!(record.id, journal.id());
        let other =
            UploadJournal::create(dir.path(), None, &Manifest::new(Some("same".into()))).unwrap();
        assert_ne!(other.id(), journal.id());
        assert_ne!(other.id(), record.id);
    }

    #[test]
    fn an_empty_journal_is_not_listed_and_a_record_leaves_no_journal() {
        let dir = tempfile::tempdir().unwrap();
        // Journals cut short at creation, before their opening was whole:
        // nothing was paid for, so there is nothing to list.
        fs::write(journal_path(dir.path(), "20261001T000000Z-empty"), b"").unwrap();
        fs::write(
            journal_path(dir.path(), "20261001T000001Z-opening"),
            &opening()[..JOURNAL_MAGIC.len()],
        )
        .unwrap();
        let listing = list_uploads(dir.path()).unwrap();
        assert!(listing.records.is_empty(), "{:?}", listing.records);
        assert!(listing.unreadable.is_empty(), "{:?}", listing.unreadable);

        let manifest = Manifest {
            name: None,
            torrent: None,
            website: None,
            entries: vec![entry("a.bin", 1)],
        };
        let record = record_upload(dir.path(), &manifest, Some("single")).unwrap();
        assert!(!journal_path(dir.path(), &record.id).exists());
        assert_eq!(list_uploads(dir.path()).unwrap().records.len(), 1);
    }

    #[test]
    fn a_leftover_journal_beside_its_record_is_not_listed() {
        let dir = tempfile::tempdir().unwrap();
        let mut journal = UploadJournal::create(dir.path(), None, &Manifest::default()).unwrap();
        let id = journal.id().to_string();
        journal.append(&entry("a.bin", 1)).unwrap();
        drop(journal);
        let manifest = Manifest {
            name: None,
            torrent: None,
            website: None,
            entries: vec![entry("a.bin", 1)],
        };
        write_manifest_file(&record_path(dir.path(), &id), &manifest, false).unwrap();
        let listing = list_uploads(dir.path()).unwrap();
        assert_eq!(listing.records.len(), 1);
        assert_eq!(listing.records[0].state, RecordState::Complete);
    }
}
