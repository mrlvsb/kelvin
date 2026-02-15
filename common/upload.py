import os
import re
import zipfile
import tarfile
from os.path import basename, dirname
from typing import List, Tuple

import magic
from django.core.exceptions import SuspiciousOperation
from django.core.files.uploadedfile import UploadedFile

from common.models import Submit
from common.utils import has_unsafe_filename

mimedetector = magic.Magic(mime=True)

SUBMIT_DROPPED_MIMES = [
    "application/x-object",
    "application/x-pie-executable",
    "application/x-sharedlib",
]


class Uploader:
    def __init__(self):
        self.count = 0

    def get_files(self):
        raise NotImplementedError()

    def upload_file(self, path: str, file, submit: Submit):
        raise NotImplementedError()

    def close(self):
        pass

    def check_file_type(self, file, type):
        if not isinstance(file, type):
            raise Exception(f"Invalid file type {type(file)}")


class ZipUploader(Uploader):
    def __init__(self, file: UploadedFile):
        super().__init__()
        self.archive = zipfile.ZipFile(file, "r")

    def get_files(self) -> List[Tuple[str, zipfile.ZipInfo]]:
        return [(f.filename, f) for f in self.archive.filelist if not f.is_dir()]

    def upload_file(self, path: str, file, submit: Submit) -> str:
        self.check_file_type(file, zipfile.ZipInfo)

        target_path = submit.source_path(path)
        os.makedirs(dirname(target_path), exist_ok=True)
        self.archive.extract(path, path=submit.dir())
        self.count += 1
        return target_path

    def close(self) -> None:
        self.archive.close()


class TarUploader(Uploader):
    def __init__(self, file: UploadedFile):
        super().__init__()
        self.archive = tarfile.open(fileobj=file, mode="r")

    def get_files(self) -> List[Tuple[str, tarfile.TarInfo]]:
        return [(f.name, f) for f in self.archive.getmembers() if not f.isdir()]

    def upload_file(self, path: str, file, submit: Submit) -> str:
        self.check_file_type(file, tarfile.TarInfo)

        target_path = submit.source_path(path)
        os.makedirs(dirname(target_path), exist_ok=True)
        self.archive.extract(path, path=submit.dir(), filter="data")
        self.count += 1
        return target_path

    def close(self) -> None:
        self.archive.close()


class FileUploader(Uploader):
    def __init__(self, paths, files):
        super().__init__()
        self.paths = paths
        self.files = files

    def get_files(self):
        return list(zip(self.paths, self.files))

    def upload_file(self, path: str, file, submit: Submit) -> str:
        self.check_file_type(file, UploadedFile)

        target_path = submit.source_path(path)
        os.makedirs(dirname(target_path), exist_ok=True)
        with open(target_path, "wb") as storage_file:
            for chunk in file.chunks():
                storage_file.write(chunk)
        self.count += 1
        return target_path


def store_uploaded_file(submit: Submit, uploader: Uploader, path: str, file):
    if path[0] == "/" or ".." in path.split("/"):
        raise SuspiciousOperation()

    target_path = uploader.upload_file(path, file, submit)

    mime = mimedetector.from_file(target_path)
    if mime in SUBMIT_DROPPED_MIMES:
        os.unlink(target_path)


IGNORED_FILEPATH_REGEX = re.compile(
    r"(__pycache__/)|(CMakeFiles/)|(\.git/)|(\.vscode/)|(\.cmake/)|(\.pyc$)|(bin/)|(obj/)"
)
MAX_UPLOAD_FILECOUNT = 200


def filter_files_by_filename(files):
    ignored_prefixes = set()

    # All files have to be traversed first, the correct order cannot be determined easily
    for path, _ in files:
        # This directory looks like a virtualenv, ignore it
        if basename(path) == "pyvenv.cfg":
            ignored_prefixes.add(dirname(path))

    def is_valid_path(path: str):
        if any(path.startswith(prefix) for prefix in ignored_prefixes):
            return False
        if IGNORED_FILEPATH_REGEX.search(path) is not None:
            return False
        return True

    return [(path, f) for (path, f) in files if is_valid_path(path)]


class TooManyFilesError(BaseException):
    pass


ZIP_EXTENSIONS = (".zip",)
TAR_EXTENSIONS = (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")


def upload_submit_files(submit: Submit, paths: List[str], files: List[UploadedFile]):
    uploader = None
    if len(paths) == 1:
        name = paths[0].lower()

        def reset_file() -> UploadedFile:
            """
            Returns first file, seeked to zero.
            This is required since checkers of file headers do not seek back.
            """
            files[0].seek(0)
            return files[0]

        # Only extract files that are explicitly named as archives.
        # Office documents (pptx, docx, odt) are zip files internally,
        # but they have to be stored as-is.
        if name.endswith(ZIP_EXTENSIONS) and zipfile.is_zipfile(reset_file()):
            uploader = ZipUploader(reset_file())
        elif name.endswith(TAR_EXTENSIONS) and tarfile.is_tarfile(reset_file()):
            uploader = TarUploader(reset_file())

    if uploader is None:
        uploader = FileUploader(paths, files)

    try:
        files = uploader.get_files()
        files = [(os.path.normpath(path), f) for (path, f) in files]
        files = [(path, f) for (path, f) in files if not has_unsafe_filename(path)]
        files = filter_files_by_filename(files)

        for path, file in files:
            if uploader.count >= MAX_UPLOAD_FILECOUNT:
                raise TooManyFilesError()
            store_uploaded_file(submit, uploader, path, file)
    finally:
        uploader.close()
