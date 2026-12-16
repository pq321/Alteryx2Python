"""Standalone equivalents of Python Tool operations, linked only when used."""
import pandas as pd

from alteryx2python.tools.python_metadata import dataframe_metadata, write_dataframe_metadata


def read_python_input(connections, line, incoming_connection_name, batch_size=1, debug=None):
    name = incoming_connection_name
    if isinstance(name, int) and not isinstance(name, bool):
        name = f'#{name}'
    if not isinstance(name, str) or name not in connections:
        available = ', '.join(connections) or '(none)'
        raise ValueError(f'Python Tool line {line}: input {name!r} is not connected. Available inputs: {available}')
    return connections[name].copy()


def read_python_metadata(connections, line, incoming_connection_name, debug=None):
    frame = incoming_connection_name
    if not isinstance(frame, pd.DataFrame):
        frame = read_python_input(connections, line, frame)
    return dataframe_metadata(frame)


def python_output(pandas_df, outgoing_connection_number, columns=None, batch_size=1, debug=None):
    if columns is not None:
        return write_dataframe_metadata(pandas_df, columns)
    return pandas_df.copy()


def python_plot(matplotlib_pyplot, outgoing_connection_number, debug=None):
    import base64
    import io

    buffer = io.BytesIO()
    matplotlib_pyplot.savefig(buffer, format='png')
    image = base64.b64encode(buffer.getvalue()).decode('ascii')
    frame = pd.DataFrame({'Plot': [f'<img src="data:image/png;base64,{image}" />']})
    return write_dataframe_metadata(frame, {'Plot': {'type': 'V_String', 'length': 2147483647}})


def python_package_installed(pkg, debug=None):
    from importlib.util import find_spec
    try:
        return find_spec(pkg) is not None
    except ModuleNotFoundError:
        return False


def python_package_version(pkg, debug=None):
    from importlib.metadata import PackageNotFoundError, version
    try:
        return version(pkg)
    except PackageNotFoundError as exc:
        raise ModuleNotFoundError(f'Package not found: {pkg}') from exc


def python_warning(msg):
    import sys
    print(msg, file=sys.stderr)


def python_digits(string, debug=False):
    if not isinstance(string, str):
        raise TypeError('Expected a string')
    return ''.join(char for char in string if char.isdigit() or char in '.,')


def install_python_packages(package, install_type=None, debug=None):
    import importlib
    import shlex
    import shutil
    import subprocess
    import sys
    from importlib.metadata import PackageNotFoundError, version
    from importlib.util import find_spec

    # A list preserves spaces in paths to local wheels.
    packages = package.split() if isinstance(package, str) else package
    if not isinstance(packages, list) or not all(isinstance(item, str) for item in packages):
        raise TypeError('Package names must be a string or list of strings')
    options = install_type or ['install']
    if isinstance(options, str):
        options = shlex.split(options)
    if not options or options[0] not in ('install', 'uninstall'):
        raise ValueError('Python Tool install_type must specify pip install or uninstall')
    if options == ['install']:
        missing = []
        for package_name in packages:
            try:
                version(package_name)
            except PackageNotFoundError:
                missing.append(package_name)
        packages = missing
    elif options == ['uninstall']:
        options = ['uninstall', '-y']
    if not packages:
        return
    if find_spec('pip') is not None:
        command = [sys.executable, '-m', 'pip', *options]
    elif uv := shutil.which('uv'):
        flags = [arg for arg in options[1:] if arg not in ('-y', '--yes')]
        command = [uv, 'pip', options[0], '--python', sys.executable, *flags]
    else:
        raise RuntimeError(f'Python Tool requires pip or uv to install packages in {sys.executable}')
    subprocess.check_call([*command, *packages])
    importlib.invalidate_caches()


def python_import_path(p):
    import sys
    from contextlib import contextmanager

    @contextmanager
    def temporary_path():
        original = sys.path
        sys.path = [str(p), *original]
        try:
            yield
        finally:
            sys.path = original

    return temporary_path()


def import_python_module(path, submodules=True, debug=None):
    import importlib.util
    import pkgutil
    import sys
    from pathlib import Path
    from uuid import uuid4

    source = Path(path).resolve(strict=True)
    if source.is_dir():
        source = source / '__init__.py'
    name = '_workflow_module_' + uuid4().hex
    spec = importlib.util.spec_from_file_location(name, source)
    if spec is None or spec.loader is None:
        raise ImportError(f'Cannot load Python module from {source}')
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        with python_import_path(source.parent):
            spec.loader.exec_module(module)
            if submodules and hasattr(module, '__path__'):
                if submodules is True:
                    for entry in pkgutil.walk_packages(module.__path__, name + '.'):
                        importlib.import_module(entry.name)
                else:
                    for child in submodules:
                        importlib.import_module('.' + child, name)
    except BaseException:
        for key in list(sys.modules):
            if key == name or key.startswith(name + '.'):
                del sys.modules[key]
        raise
    return module


def python_module_loader(path=None, debug=False):
    from pathlib import Path
    from types import SimpleNamespace
    source = Path(path).resolve(strict=True)

    def load(if_pkg_load_submodules=True):
        return import_python_module(source, if_pkg_load_submodules, debug)

    return SimpleNamespace(path=str(source), debug=debug, is_file=source.is_file(), is_dir=source.is_dir(),
                           containing_dir=str(source.parent), module=source.stem if source.is_file() else source.name,
                           extension=source.suffix if source.is_file() else '', importPythonModule=load)


def python_subprocess(args_list, debug=None):
    import subprocess
    result = subprocess.run(args_list, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    message = result.stdout.rstrip()
    error = subprocess.CalledProcessError(result.returncode, args_list, output=message) if result.returncode else None
    return {'msg': message, 'success': error is None, 'err': error,
            'err_type': message.split('\n')[-1].split(':')[0] if error else None}


def python_temp_format(temp_format, debug=None):
    # Designer's on-disk cache is replaced by direct DataFrame transfers.
    import logging
    logging.getLogger('workflow.python').debug('In-memory exchange, no %s cache needed', temp_format)


def python_tool_help(debug=None):
    print('Python Tool: read, readMetadata, write, writePlot, getIncomingConnectionNames, '
          'getWorkflowConstant, getWorkflowConstants, getWorkflowConstantNames, '
          'importPythonModule, installPackages, setTempFormatAs')
