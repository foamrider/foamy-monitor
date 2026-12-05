//! Keep trades the prepared inode for the live one in one rename. The private
//! hard link pins our inode until the trial ends. Recovery can thus tell an
//! external save of identical bytes from the file Keep actually published.
use std::fs::{self, DirBuilder, File};
use std::io;
use std::os::fd::AsRawFd as _;
use std::os::unix::fs::{DirBuilderExt as _, MetadataExt as _, OpenOptionsExt as _};
use std::path::{Path, PathBuf};

use foamy_helper::{fs::write_atomic, io::read_limited};
use rustix::fs::{CWD, RenameFlags, renameat_with};
use sha2::{Digest as _, Sha256};

pub const LIMIT: u64 = 16 << 20;

pub struct Revision {
    pub text: String,
    pub stamp: String,
    mode: u32,
}

impl Revision {
    pub fn read(path: &Path) -> io::Result<Self> {
        let file = File::options()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK | libc::O_NOCTTY)
            .open(path)?;
        let meta = file.metadata()?;
        if !meta.is_file() || meta.uid() != rustix::process::geteuid().as_raw() {
            return Err(io::Error::other(format!(
                "{} must be a regular file owned by this user",
                path.display()
            )));
        }
        let key = |m: &fs::Metadata| {
            format!(
                "{}:{}:{}:{}:{}:{}",
                m.dev(),
                m.ino(),
                m.mode(),
                m.len(),
                m.mtime(),
                m.mtime_nsec()
            )
        };
        let key_before = key(&meta);
        let bytes = read_limited(&file, LIMIT)?;
        if key(&file.metadata()?) != key_before {
            return Err(io::Error::other(format!(
                "{} changed while reading",
                path.display()
            )));
        }
        let stamp = format!("{key_before}:{:x}", Sha256::digest(&bytes));
        let text =
            String::from_utf8(bytes).map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
        Ok(Self {
            text,
            stamp,
            mode: meta.mode() & 0o777,
        })
    }
}

// Keep all operations on journal entries relative to one pinned directory,
// even if its visible name is concurrently replaced.
struct Directory(File);
impl Directory {
    fn open(path: &Path) -> io::Result<Self> {
        let fd = File::options()
            .read(true)
            .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
            .open(path)?;
        let m = fd.metadata()?;
        if m.mode() & 0o077 != 0 || m.uid() != rustix::process::geteuid().as_raw() {
            return Err(io::Error::other("Unsafe display test journal"));
        }
        Ok(Self(fd))
    }
    fn key(&self) -> io::Result<String> {
        let m = self.0.metadata()?;
        Ok(format!("{}:{}", m.dev(), m.ino()))
    }
    fn entry(&self, name: &str) -> PathBuf {
        PathBuf::from(format!("/proc/self/fd/{}/{}", self.0.as_raw_fd(), name))
    }
}

fn same_file(left: &Path, right: &Path) -> io::Result<bool> {
    let left = fs::symlink_metadata(left)?;
    let right = fs::symlink_metadata(right)?;
    Ok((left.dev(), left.ino()) == (right.dev(), right.ino()))
}

pub struct Exchange {
    path: PathBuf,
    dir: PathBuf,
}

impl Exchange {
    pub fn new(path: PathBuf, token: &str) -> Result<Self, String> {
        if token.len() != 32 || !token.bytes().all(|b| b.is_ascii_hexdigit()) {
            return Err("Invalid display test token".into());
        }
        let dir = path.with_file_name(format!(".foamy-monitor-{token}"));
        Ok(Self { path, dir })
    }

    // Publish only after the state file records the stamp returned here.
    pub fn prepare(&self, before: &Revision, after: &str) -> io::Result<String> {
        let parent = self
            .path
            .parent()
            .ok_or_else(|| io::Error::other("Missing settings directory"))?;
        let meta = parent.metadata()?;
        if meta.uid() != rustix::process::geteuid().as_raw() || meta.mode() & 0o002 != 0 {
            return Err(io::Error::other("Unsafe settings directory"));
        }
        DirBuilder::new().mode(0o700).create(&self.dir)?;
        let dir = Directory::open(&self.dir)?;
        let ours = dir.entry("ours");
        write_atomic(&ours, after.as_bytes(), before.mode)?;
        fs::hard_link(&ours, dir.entry("swap"))?;
        Ok(format!("{}/{}", dir.key()?, Revision::read(&ours)?.stamp))
    }

    fn journal<'a>(&self, receipt: &'a str) -> io::Result<(Directory, &'a str)> {
        let dir = Directory::open(&self.dir)?;
        let (key, stamp) = receipt
            .split_once('/')
            .ok_or_else(|| io::Error::other("Invalid display test receipt"))?;
        if dir.key()? != key {
            return Err(io::Error::other("Display test journal changed"));
        }
        Ok((dir, stamp))
    }

    pub fn publish(&self, receipt: &str, expected: &str, changed: &str) -> Result<(), String> {
        let (dir, _) = self.journal(receipt).map_err(|e| e.to_string())?;
        let swap = dir.entry("swap");
        renameat_with(CWD, &swap, CWD, &self.path, RenameFlags::EXCHANGE)
            .map_err(|e| e.to_string())?;
        // Test the actual displaced revision, including same-content replacements.
        if Revision::read(&swap).is_ok_and(|old| old.stamp == expected) {
            Ok(())
        } else {
            Err(changed.into())
        }
    }

    pub fn conflict(&self) -> String {
        format!(
            "Configuration changed externally; its backup is in {}",
            self.dir.display()
        )
    }

    pub fn restore(&self, receipt: &str) -> Result<bool, String> {
        self.restore_inner(receipt)
            .map_err(|error| format!("{} ({error})", self.conflict()))
    }

    fn restore_inner(&self, receipt: &str) -> io::Result<bool> {
        let (dir, stamp) = self.journal(receipt)?;
        let ours = dir.entry("ours");
        let swap = dir.entry("swap");
        if same_file(&ours, &swap)? {
            return Ok(false); // Recorded before exchange; no publication.
        }
        if fs::symlink_metadata(&swap)?.is_dir() {
            // A directory cannot be hard-linked. Return a raced-in directory
            // by exchange and keep the displaced entry if it raced again.
            if Revision::read(&self.path).is_ok_and(|live| live.stamp == stamp) {
                renameat_with(CWD, &swap, CWD, &self.path, RenameFlags::EXCHANGE)?;
                if same_file(&ours, &swap)? {
                    return Ok(true);
                }
            }
            return Err(io::Error::other("live entry changed type"));
        }
        let undo = dir.entry("undo");
        match fs::hard_link(&swap, &undo) {
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => (),
            result => result?,
        }
        if same_file(&undo, &swap)? {
            if !Revision::read(&self.path).is_ok_and(|live| live.stamp == stamp) {
                return Err(io::Error::other("live revision changed"));
            }
            // Retain the actual displaced entry even if it changed after our
            // read. An interrupted rollback can see which side owns it.
            renameat_with(CWD, &undo, CWD, &self.path, RenameFlags::EXCHANGE)?;
        }
        if Revision::read(&undo).is_ok_and(|displaced| displaced.stamp == stamp) {
            return Ok(true);
        }
        // A save won the race with the rollback exchange. Restore it only
        // while the live name is still ours to vacate. Retain all candidates
        // if a third writer wins the name during this repair.
        let captured = dir.entry("withdrawn");
        if fs::symlink_metadata(&captured).is_err_and(|e| e.kind() == io::ErrorKind::NotFound) {
            if !same_file(&self.path, &swap)? {
                return Err(io::Error::other("another save arrived during recovery"));
            }
            renameat_with(CWD, &self.path, CWD, &captured, RenameFlags::NOREPLACE)?;
        }
        let latest = if same_file(&captured, &swap)? {
            &undo
        } else {
            &captured
        };
        match fs::hard_link(latest, &self.path) {
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => (),
            result => result?,
        }
        Err(io::Error::other("another save arrived during recovery"))
    }

    // Only our fixed names in the private, trial-specific directory.
    pub fn cleanup(&self, receipt: &str, before_stamp: &str) -> io::Result<()> {
        let dir = match self.journal(receipt) {
            Ok((dir, _)) => dir,
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(()),
            Err(e) => return Err(e),
        };
        let swap = dir.entry("swap");
        // An editor may still hold the old inode open after publication.
        // Retain an edited displacement unless it is already the live file.
        if fs::symlink_metadata(&swap).is_ok()
            && !same_file(&swap, &dir.entry("ours"))?
            && !same_file(&swap, &self.path).unwrap_or(false)
            && !Revision::read(&swap).is_ok_and(|r| r.stamp == before_stamp)
        {
            return Err(io::Error::other(self.conflict()));
        }
        for name in ["withdrawn", "undo", "swap", "ours"] {
            match fs::remove_file(dir.entry(name)) {
                Err(error) if error.kind() == io::ErrorKind::NotFound => (),
                result => result?,
            }
        }
        match fs::remove_dir(&self.dir) {
            Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
            result => result,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_save_at_exchange_is_recovered_even_if_the_worker_dies() {
        let temp = std::env::temp_dir().join(format!(
            "foamy-exchange-{}",
            crate::display::token().unwrap()
        ));
        DirBuilder::new().mode(0o700).create(&temp).unwrap();
        let path = temp.join("settings");
        fs::write(&path, "initial").unwrap();
        let before = Revision::read(&path).unwrap();
        let token = crate::display::token().unwrap();
        let exchange = Exchange::new(path.clone(), &token).unwrap();
        let receipt = exchange.prepare(&before, "proposed").unwrap();
        // Omarchy publishes by rename. Even equal bytes can belong to a
        // newer inode whose owner still has it open for further changes.
        let other = temp.join("external");
        fs::write(&other, "initial").unwrap();
        let newer = File::open(&other).unwrap();
        fs::rename(other, &path).unwrap();
        assert!(
            exchange
                .publish(&receipt, &before.stamp, "changed")
                .is_err()
        );
        let recovery = Exchange::new(path.clone(), &token).unwrap();
        assert!(recovery.restore(&receipt).unwrap());
        assert!(recovery.restore(&receipt).unwrap());
        assert_eq!(
            path.metadata().unwrap().ino(),
            newer.metadata().unwrap().ino()
        );
        assert_eq!(fs::read_to_string(&path).unwrap(), "initial");
        recovery.cleanup(&receipt, &before.stamp).unwrap();
        fs::remove_dir_all(temp).unwrap();
    }

    #[test]
    fn interrupted_rollback_preserves_the_writer_it_actually_displaced() {
        let temp = std::env::temp_dir().join(format!(
            "foamy-rollback-{}",
            crate::display::token().unwrap()
        ));
        DirBuilder::new().mode(0o700).create(&temp).unwrap();
        let path = temp.join("settings");
        fs::write(&path, "previous").unwrap();
        let before = Revision::read(&path).unwrap();
        let token = crate::display::token().unwrap();
        let exchange = Exchange::new(path.clone(), &token).unwrap();
        let receipt = exchange.prepare(&before, "proposal").unwrap();
        exchange
            .publish(&receipt, &before.stamp, "changed")
            .unwrap();
        // Replay a process death at the kernel boundary: the original had
        // just been exchanged back over a competing save during rollback.
        let undo = exchange.dir.join("undo");
        fs::hard_link(exchange.dir.join("swap"), &undo).unwrap();
        let other = temp.join("external");
        fs::write(&other, "later edit").unwrap();
        fs::rename(other, &path).unwrap();
        renameat_with(CWD, &undo, CWD, &path, RenameFlags::EXCHANGE).unwrap();
        assert!(exchange.restore(&receipt).is_err());
        assert_eq!(fs::read_to_string(&path).unwrap(), "later edit");
        assert_eq!(
            fs::read_to_string(exchange.dir.join("swap")).unwrap(),
            "previous"
        );
        fs::remove_dir_all(temp).unwrap();
    }
}
