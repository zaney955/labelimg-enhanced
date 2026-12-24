import io
import logging
import os
import pickle
import tempfile


class _SettingsUnpickler(pickle.Unpickler):
    """Load settings written before modules moved out of top-level ``libs``."""

    def find_class(self, module, name):
        if (
            module in ('libs.labelFile', 'labelimg.labelFile')
            and name == 'LabelFileFormat'
        ):
            from labelimg.annotations.domain.model import AnnotationFormat

            return AnnotationFormat
        return super().find_class(module, name)


class Settings(object):
    def __init__(self):
        config_dir = os.environ.get(
            'LABELIMG_CONFIG_DIR',
            os.path.expanduser("~"),
        )
        self.data = {}
        self.load_error = None
        self.backup_path = None
        self.path = os.path.join(config_dir, '.labelImgSettings.pkl')

    def __setitem__(self, key, value):
        self.data[key] = value

    def __getitem__(self, key):
        return self.data[key]

    def get(self, key, default=None):
        if key in self.data:
            return self.data[key]
        return default

    def save(self):
        if not self.path:
            return False
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        fd, staged = tempfile.mkstemp(prefix=".labelimg-settings-", dir=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                pickle.dump(self.data, stream, pickle.HIGHEST_PROTOCOL)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(staged, self.path)
        finally:
            if os.path.exists(staged):
                os.remove(staged)
        return True

    def load(self):
        self.load_error = self.backup_path = None
        if not self.path:
            return False
        try:
            with open(self.path, "rb") as stream:
                contents = stream.read()
        except FileNotFoundError:
            return False
        except OSError as error:
            self.load_error = str(error)
            logging.getLogger(__name__).warning("Cannot read %s: %s", self.path, error)
            return False
        try:
            data = _SettingsUnpickler(io.BytesIO(contents)).load()
            if not isinstance(data, dict):
                raise ValueError("Expected a settings dictionary")
        except Exception as error:
            self.load_error = str(error)
            try:
                with tempfile.NamedTemporaryFile(
                    prefix=".labelimg-settings-", suffix=".corrupt", delete=False,
                    dir=os.path.dirname(os.path.abspath(self.path)),
                ) as backup:
                    backup.write(contents)
                self.backup_path = backup.name
            except OSError as backup_error:
                self.load_error += " (backup failed: %s)" % backup_error
            logging.getLogger(__name__).warning(
                "Cannot load %s: %s (backup: %s)", self.path, self.load_error, self.backup_path
            )
            return False
        self.data = data
        return True

    def reset(self):
        if os.path.exists(self.path):
            os.remove(self.path)
            print('Remove setting pkl file ${0}'.format(self.path))
        self.data = {}
        self.path = None
