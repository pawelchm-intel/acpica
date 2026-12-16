#!/usr/bin/env python3
"""Build the ACPICA Windows binaries with an LLVM/MinGW-w64 toolchain.

Used by .github/workflows/windows-build-llvm-mingw.yml. Visual Studio is not
involved: clang compiles, lld links and llvm-ar creates the library. The
project files in generate/msvc2017 are only read, as the description of what
the Windows build consists of:

  - which sources each program is made of (ClCompile items),
  - its preprocessor definitions and include directories for the chosen
    configuration,
  - how the iASL lexers and parsers are generated (CustomBuild commands),
  - what the result is called (the "copy ... ..\\..\\libraries\\<name>" post
    build step).

Compiler and linker options of the projects are MSVC specific and are not
used; see cflags()/link() for what is passed instead.

Compilation continues after an error, so that one run reports every source
that does not compile. The exit status is 0 only if everything was built.
"""

import argparse
import concurrent.futures
import os
import re
import shutil
import subprocess
import sys
import threading
import xml.etree.ElementTree as ET
from pathlib import Path

NS = '{http://schemas.microsoft.com/developer/msbuild/2003}'
REPO = Path(__file__).resolve().parents[2]
PROJECT_DIR = REPO / 'generate' / 'msvc2017'

# Definitions from the projects that make no sense outside MSVC:
# __STDC__ is predefined by clang, the projects define it for the MS headers.
DROPPED_DEFINES = {'__STDC__', '%(PreprocessorDefinitions)', ''}

_log_lock = threading.Lock()
_log_file = None


def log(text, console=True):
    with _log_lock:
        if console:
            print(text, flush=True)
        if _log_file:
            _log_file.write(text + '\n')
            _log_file.flush()


class FileIndex:
    """Resolves the paths written in the projects, which were typed on a
    case-insensitive file system (..\\..\\source\\COMPONENTS\\...)."""

    def __init__(self, root):
        self.by_lower = {}
        for directory, _, files in os.walk(root):
            for name in files:
                path = Path(directory) / name
                self.by_lower[str(path).lower()] = path

    def resolve(self, project_relative):
        path = os.path.normpath(PROJECT_DIR / project_relative.replace('\\', '/'))
        return self.by_lower.get(path.lower())


class Project:
    def __init__(self, path, config, index, gen_dir):
        self.name = path.stem
        self.path = path
        self.gen_dir = gen_dir
        self.errors = []
        root = ET.parse(path).getroot()
        wanted = f"'$(Configuration)|$(Platform)'=='{config}|Win32'"

        def for_config(element):
            return element.get('Condition', wanted).replace(' ', '') == wanted

        def setting(group_tag, *tags):
            """Text of <group_tag ...config...>/<tags...>, last one wins."""
            value = None
            for group in root.iter(NS + group_tag):
                if group.get('Condition') is None or not for_config(group):
                    continue
                node = group
                for tag in tags:
                    node = node.find(NS + tag) if node is not None else None
                if node is not None and node.text:
                    value = node.text.strip()
            return value

        self.type = setting('PropertyGroup', 'ConfigurationType')
        defines = setting('ItemDefinitionGroup', 'ClCompile', 'PreprocessorDefinitions') or ''
        self.defines = [d for d in defines.split(';') if d.strip() not in DROPPED_DEFINES]
        includes = setting('ItemDefinitionGroup', 'ClCompile', 'AdditionalIncludeDirectories') or ''
        self.includes = []
        for entry in includes.split(';'):
            entry = entry.strip()
            if not entry or entry.startswith('%('):
                continue
            # "." is the project directory, where the MSVC build generates the parsers
            path = gen_dir if entry == '.' else Path(os.path.normpath(PROJECT_DIR / entry.replace('\\', '/')))
            if path not in self.includes:
                self.includes.append(path)

        # Result name, from: copy <project>\<project>.exe ..\..\libraries\<name>
        copy = setting('ItemDefinitionGroup', 'PostBuildEvent', 'Command') or ''
        match = re.search(r'libraries\\([\w.]+)\s*$', copy)
        if not match or self.type not in ('Application', 'StaticLibrary'):
            raise SystemExit(f'{path.name}: no usable {config}|Win32 configuration')
        self.output = match.group(1)
        if self.type == 'StaticLibrary':
            # acpica.lib -> libacpica.a, the MinGW naming
            self.output = 'lib' + Path(self.output).stem + '.a'

        # Sources. Names without a directory are generated (lexers and parsers).
        self.sources = []
        self.generated = []
        for item in root.iter(NS + 'ClCompile'):
            include = item.get('Include')
            if not include:
                continue
            if '\\' not in include:
                self.generated.append(gen_dir / include)
                continue
            source = index.resolve(include)
            if source is None:
                self.errors.append(f'{path.name}: source not found: {include}')
            else:
                self.sources.append(source)

        # Generator steps, in project order (the m4 step that creates
        # aslcompiler.y precedes the bison step that consumes it)
        self.custom_builds = []
        for item in root.iter(NS + 'CustomBuild'):
            include = item.get('Include')
            command = None
            for node in item.findall(NS + 'Command'):
                if for_config(node) and node.text:
                    command = node.text.strip()
            if not command:
                continue
            source = gen_dir / include if '\\' not in include else index.resolve(include)
            if source is None:
                self.errors.append(f'{path.name}: generator input not found: {include}')
            else:
                self.custom_builds.append((source, command))


def run(argv, cwd=None, stdout_path=None):
    """Runs a tool; returns (exit status, combined output)."""
    try:
        if stdout_path:
            with open(stdout_path, 'wb') as out:
                proc = subprocess.run(argv, cwd=cwd, stdout=out, stderr=subprocess.PIPE)
            return proc.returncode, proc.stderr.decode(errors='replace')
        proc = subprocess.run(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return proc.returncode, proc.stdout.decode(errors='replace')
    except OSError as error:
        return 127, f'cannot run {argv[0]}: {error}'


def generate(project, args):
    """Runs the CustomBuild commands of a project (flex, m4, bison) in the
    directory for generated files. Returns the number of failed steps."""
    tools = {'flex': args.flex, 'bison': args.bison, 'm4': args.m4}
    project.gen_dir.mkdir(parents=True, exist_ok=True)
    failed = 0
    for source, command in project.custom_builds:
        macros = {
            '%(FullPath)': str(source),
            '%(Filename)': source.stem,
            '%(RootDir)%(Directory)': str(source.parent) + os.sep,
        }
        argv = []
        for word in command.split():
            for macro, value in macros.items():
                word = word.replace(macro, value)
            argv.append(word)
        if '%(' in ' '.join(argv) or argv[0] not in tools:
            log(f'error: {project.name}: unsupported generator command: {command}')
            failed += 1
            continue
        argv[0] = tools[argv[0]]
        stdout_path = None
        if '>' in argv:                     # m4 ... > aslcompiler.y
            position = argv.index('>')
            stdout_path = project.gen_dir / argv[position + 1]
            argv = argv[:position]
        log('  ' + ' '.join(argv) + (f' > {stdout_path.name}' if stdout_path else ''))
        if args.dry_run:
            continue
        status, output = run(argv, cwd=project.gen_dir, stdout_path=stdout_path)
        if output.strip():
            log(output.rstrip())
        if status != 0:
            log(f'error: {project.name}: generator failed with exit status {status}: {source.name}')
            failed += 1
    return failed


def cflags(project, args):
    flags = ['-O0', '-g'] if args.config == 'Debug' else ['-O2']
    flags += ['-Wall']
    flags += args.cflags
    flags += [f'-D{define}' for define in project.defines]
    flags += [f'-I{include}' for include in project.includes]
    return flags


def compile_one(project, source, obj, flags, args):
    argv = [args.cc, '-c', *flags, str(source), '-o', str(obj)]
    if args.dry_run:
        return source, 0, ''
    status, output = run(argv)
    return source, status, output


def response_file(path, items):
    # Forward slashes: a backslash is an escape character in a response file
    path.write_text('\n'.join(Path(item).as_posix() for item in items) + '\n')
    return '@' + path.as_posix()


def link(project, objects, result, args):
    result.unlink(missing_ok=True)
    rsp = response_file(result.with_suffix('.rsp'), objects)
    if project.type == 'StaticLibrary':
        argv = [args.ar, 'rcs', str(result), rsp]
    else:
        # -static: no dependency on toolchain DLLs, only on Windows itself
        argv = [args.cc, rsp, '-o', str(result), '-static']
        argv += ['-g'] if args.config == 'Debug' else ['-s']
        argv += args.ldflags
    log('  ' + ' '.join(argv))
    if args.dry_run:
        return True
    status, output = run(argv)
    if output.strip():
        log(output.rstrip())
    return status == 0 and result.exists()


def build(project, args, pool):
    """Returns a list of problems; empty when the project was built."""
    log(f'\n=== {project.name} -> {project.output} '
        f'({len(project.sources) + len(project.generated)} sources)')
    problems = list(project.errors)
    for problem in problems:
        log('error: ' + problem)

    if project.custom_builds:
        if generate(project, args):
            return problems + [f'{project.name}: generating the lexers/parsers failed']

    obj_dir = args.build_dir / project.name
    obj_dir.mkdir(parents=True, exist_ok=True)
    flags = cflags(project, args)
    log('  ' + ' '.join([args.cc, '-c', *flags, '<source>', '-o', '<object>']))

    jobs = []
    objects = []
    for number, source in enumerate(project.sources + project.generated):
        # Numbered: one project may hold equally named sources from different directories
        obj = obj_dir / f'{number:03d}_{source.stem}.o'
        objects.append(obj)
        jobs.append(pool.submit(compile_one, project, source, obj, flags, args))

    failed = []
    warnings = 0
    for job in jobs:
        source, status, output = job.result()
        warnings += len(re.findall(r': warning: ', output))
        if status != 0:
            failed.append(source)
            log(f'--- {source} (FAILED, exit status {status})\n{output.rstrip()}')
        elif output.strip():
            # Warnings go to the log file only, the console shows errors
            log(f'--- {source}\n{output.rstrip()}', console=False)
    log(f'  compiled {len(jobs) - len(failed)} of {len(jobs)}, {warnings} warning(s)')
    project.warnings = warnings
    if failed:
        return problems + [f'{project.name}: does not compile: {source.relative_to(REPO) if source.is_relative_to(REPO) else source}'
                           for source in failed]
    if problems:
        return problems

    result = obj_dir / project.output
    if not link(project, objects, result, args):
        return [f'{project.name}: linking {project.output} failed']
    if not args.dry_run:
        args.out_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(result, args.out_dir / project.output)
    return []


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--config', choices=['Release', 'Debug'], default='Release')
    parser.add_argument('--cc', default='clang', help='C compiler driver (also links)')
    parser.add_argument('--ar', default='llvm-ar')
    parser.add_argument('--flex', default='flex')
    parser.add_argument('--bison', default='bison')
    parser.add_argument('--m4', default='m4')
    parser.add_argument('--cflags', default='', help='additional compiler options')
    parser.add_argument('--ldflags', default='', help='additional linker options')
    parser.add_argument('--build-dir', type=Path, default=REPO / 'generate' / 'llvm-mingw-build')
    parser.add_argument('--out-dir', type=Path, default=REPO / 'libraries')
    parser.add_argument('--log', type=Path, help='file that receives the complete output, warnings included')
    parser.add_argument('--jobs', type=int, default=os.cpu_count() or 2)
    parser.add_argument('--project', action='append', help='build only this project (may be repeated)')
    parser.add_argument('--dry-run', action='store_true', help='show the commands, run nothing')
    args = parser.parse_args()
    args.cflags = args.cflags.split()
    args.ldflags = args.ldflags.split()
    args.build_dir = args.build_dir.resolve()
    args.out_dir = args.out_dir.resolve()

    global _log_file
    if args.log:
        args.log.parent.mkdir(parents=True, exist_ok=True)
        _log_file = open(args.log, 'w', encoding='utf-8')

    index = FileIndex(REPO / 'source')
    projects = []
    for path in sorted(PROJECT_DIR.glob('*.vcxproj')):
        if args.project and path.stem.lower() not in [name.lower() for name in args.project]:
            continue
        projects.append(Project(path, args.config, index, args.build_dir / path.stem / 'generated'))
    if not projects:
        raise SystemExit('no projects to build')

    log(f'configuration: {args.config}, compiler: {args.cc}, jobs: {args.jobs}')
    problems = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        for project in projects:
            problems[project.name] = build(project, args, pool)

    log('\n=== Summary')
    for project in projects:
        state = 'FAILED' if problems[project.name] else 'ok'
        log(f'{project.name:14} {project.output:20} {state:7} {getattr(project, "warnings", 0)} warning(s)')
    failures = [problem for project in projects for problem in problems[project.name]]
    if failures:
        log(f'\n{len(failures)} problem(s):')
        for problem in failures:
            log('  ' + problem)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
