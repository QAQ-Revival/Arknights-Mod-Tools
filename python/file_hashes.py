"""Content hashes remembered by what NTFS records about a file.

A build compares thousands of game bundles, generated bundles and Mod resources by
content. Reading them all takes minutes for a large library, while a change usually
concerns a handful. A file whose identity, size, times and change journal number are
those of an earlier reading still has that content, so only new and changed files are
read. Any change to a file, even a hard link added or removed, gives it a new journal
number: whoever wants a file remembered must leave it alone.
"""
import ctypes
import hashlib
import msvcrt
import os
import tempfile
from ctypes import wintypes

GENERIC_READ, FILE_SHARE_READ, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL = 0x80000000, 1, 3, 0x80
GENERIC_WRITE, FILE_SHARE_DELETE, CREATE_NEW = 0x40000000, 4, 1
FSCTL_READ_FILE_USN_DATA, FSCTL_WRITE_USN_CLOSE_RECORD = 0x900EB, 0x900EF
INVALID_HANDLE = ctypes.c_void_p(-1).value


class _FileInformation(ctypes.Structure):
    _fields_ = [('attributes', wintypes.DWORD), ('created', wintypes.FILETIME), ('accessed', wintypes.FILETIME), ('written', wintypes.FILETIME),
        ('volume', wintypes.DWORD), ('size_high', wintypes.DWORD), ('size_low', wintypes.DWORD), ('links', wintypes.DWORD),
        ('index_high', wintypes.DWORD), ('index_low', wintypes.DWORD)]


class _BasicInformation(ctypes.Structure):
    _fields_ = [('created', ctypes.c_longlong), ('accessed', ctypes.c_longlong), ('written', ctypes.c_longlong), ('changed', ctypes.c_longlong), ('attributes', wintypes.DWORD)]


kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
kernel32.CreateFileW.restype = wintypes.HANDLE
kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
kernel32.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(_FileInformation)]
kernel32.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
kernel32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]


def _stamp(handle):
    """What identifies this state of the file, or None on a volume without a change journal.
    The loader writes the same text for a file it verified (native/validation.cpp)."""
    information, basic = _FileInformation(), _BasicInformation()
    if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(information)) or not kernel32.GetFileInformationByHandleEx(handle, 0, ctypes.byref(basic), ctypes.sizeof(basic)):
        return None
    versions, record, size = (wintypes.WORD * 2)(2, 3), ctypes.create_string_buffer(1024), wintypes.DWORD()
    if not kernel32.DeviceIoControl(handle, FSCTL_READ_FILE_USN_DATA, versions, ctypes.sizeof(versions), record, len(record), ctypes.byref(size), None):
        return None
    # The journal number follows two file references: 8 bytes each in record version 2, 16 in version 3.
    offset = {2: 24, 3: 40}.get(int.from_bytes(record.raw[4:6], 'little'))
    usn = int.from_bytes(record.raw[offset:offset + 8], 'little', signed=True) if offset and size.value >= offset + 8 else 0
    if usn <= 0:
        return None
    return ':'.join(map(str, (information.volume, (information.index_high << 32) | information.index_low,
        (information.size_high << 32) | information.size_low, basic.written, basic.changed, basic.created, usn)))


def _plain(file):
    with open(file, 'rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def write_bundle(temporary, data, publish):
    """Keep other writers out from creation through the rename and the final stamp.
    A later open by name could see another file and give it the digest of our bytes."""
    handle = kernel32.CreateFileW(str(temporary), GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_DELETE,
                                  None, CREATE_NEW, FILE_ATTRIBUTE_NORMAL, None)
    if handle in (None, INVALID_HANDLE):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
    except OSError:
        kernel32.CloseHandle(handle)
        raise
    with os.fdopen(fd, 'wb') as stream:
        stream.write(data)
        stream.flush()
        publish()
        # A regular close changes the USN. Ask NTFS to record it while the writer
        # still holds this exact file. Without a stable record the loader hashes it.
        usn, size = ctypes.c_longlong(), wintypes.DWORD()
        if kernel32.DeviceIoControl(handle, FSCTL_WRITE_USN_CLOSE_RECORD, None, 0, ctypes.byref(usn),
                                    ctypes.sizeof(usn), ctypes.byref(size), None) and size.value == 8 and usn.value > 0:
            stamp = _stamp(handle)
            if stamp and stamp.endswith(':' + str(usn.value)):
                return stamp
    return None


class FileHashes:
    """SHA-256 of files, read from the file only when it is not the one remembered."""

    def __init__(self, store=None):
        self.store, self.known, self.used, self.read = store, {}, {}, 0
        self.verified = set()
        if store:
            if os.path.islink(store):
                raise ValueError('Linked hash store is not supported')
            try:
                with open(store, encoding='utf-8') as stream:
                    self.known = dict(line.split() for line in stream if len(line.split()) == 2)
            except (OSError, ValueError):
                pass  # Without a store every file is read once.

    def learn(self, verified):
        """Take over what the loader verified: each line of its record is the hash it
        found and the stamp of the file."""
        try:
            if not os.path.islink(verified):
                with open(verified, encoding='utf-8') as stream:
                    for line in stream:
                        fields = line.split()
                        if len(fields) == 2 and len(fields[0]) == 64:
                            self.known.setdefault(fields[1], fields[0])
        except OSError:
            pass  # Nothing verified there yet.

    def digest(self, file):
        # Writers are kept out between taking the stamp and the end of the reading it stands for.
        handle = kernel32.CreateFileW(str(file), GENERIC_READ, FILE_SHARE_READ, None, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, None)
        if handle in (None, INVALID_HANDLE):
            self.read += 1
            return _plain(file)
        try:
            stamp = _stamp(handle)
            value = self.known.get(stamp) if stamp else None
            if value is not None:
                self.used[stamp] = value
                return value
            # The Python stream takes ownership only when we need to read the bytes.
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
            handle = None
        finally:
            if handle is not None:
                kernel32.CloseHandle(handle)
        with os.fdopen(fd, 'rb') as stream:
            value = hashlib.file_digest(stream, 'sha256').hexdigest()
            self.read += 1
            if stamp:
                self.known[stamp] = self.used[stamp] = value
                if os.fspath(file).lower().endswith('.ab'):
                    self.verified.add(value + '\t' + stamp)
            return value

    def written(self, stamp, digest):
        if stamp:
            self.verified.add(digest + '\t' + stamp)

    def share_verified(self, cache):
        """Only share bundles hashed or written under a lock in this build. The
        worker's persisted hash store is not evidence for the loader. The loader
        checks every current stamp itself and prunes records for obsolete files."""
        if not self.verified or cache.is_symlink():
            return
        try:
            try:
                previous = set(cache.read_bytes().split(b'\n'))
            except FileNotFoundError:
                previous = set()
            previous.discard(b'')
            added = {line.encode('ascii') for line in self.verified} - previous
            if not added:
                return
            with tempfile.NamedTemporaryFile(dir=cache.parent, delete_on_close=False) as stream:
                stream.writelines(line + b'\n' for line in sorted(previous | added))
                stream.close()
                os.replace(stream.name, cache)
        except OSError:
            pass  # The loader can verify any missing entries by reading their bytes.

    def save(self, *, only_used):
        """A build of the whole library keeps what it met, so the store does not grow with files that are gone."""
        if not self.store:
            return
        temporary = self.store + '.new'
        try:
            with open(temporary, 'w', encoding='utf-8', newline='') as stream:
                stream.writelines(stamp + ' ' + value + chr(10) for stamp, value in (self.used if only_used else self.known).items())
            os.replace(temporary, self.store)
        except OSError:
            pass  # Not kept: the next build reads those files again.
