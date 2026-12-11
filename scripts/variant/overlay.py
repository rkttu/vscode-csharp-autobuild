"""Apply a checked, minimal C# integration overlay to a disposable upstream checkout."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import zipfile

import versioning

IDENTITY_FILES = (
    "src/constants/csharpExtensionId.ts",
    "src/lsptoolshost/logging/loggingUtils.ts",
)
LEGACY_RAZOR_IDENTITY_FILE = "src/razor/src/razorExtensionId.ts"
INTEGRATION_FILES = ("tasks/packaging/offlinePackagingTasks.ts", "src/coreclrDebug/activate.ts", "package.json",
                     ".vscodeignore", "README.md")
FILE_APP_COMMAND = "netcoredbg.debugActiveFile"
FILE_APP_WHEN = "editorTextFocus && editorLangId == csharp && !inDebugMode"
FILE_APP_MODULES = ("entry.cjs", "runtime.cjs", "classify.cjs", "web.cjs", "recovery.cjs")
FILE_APP_SNIPPETS = "./.netcoredbg/snippets/fba-csharp.json"
FILE_APP_ASSETS = ("snippets/fba-csharp.json", "snippets/NOTICE.md", "snippets/examples-LICENSE.txt")


def install_file_app_snippets(source, package, repo):
    """Register owned C# snippets while preserving upstream snippet registrations."""
    snippets = package.setdefault("contributes", {}).setdefault("snippets", [])
    if any(entry.get("path") == FILE_APP_SNIPPETS for entry in snippets):
        raise ValueError("File-app snippets are already registered")
    for asset in FILE_APP_ASSETS:
        destination = source / ".netcoredbg" / asset
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(repo / "scripts/variant/file-based-apps" / asset, destination)
    snippets.append({"language": "csharp", "path": FILE_APP_SNIPPETS})


def install_file_app_support(source, package, repo):
    """Add owned modules and a manifest entry wrapper; do not rewrite upstream JS/TS."""
    original_main = package.get("main")
    normalized_main = original_main.replace("\\", "/") if isinstance(original_main, str) else ""
    if not normalized_main or normalized_main.startswith("/") or ":" in normalized_main \
            or ".." in normalized_main.split("/") or normalized_main.startswith("./.netcoredbg/"):
        raise ValueError("Unexpected upstream extension entry point")
    if any(binding.get("key", "").lower() == "f5"
           for binding in package.get("contributes", {}).get("keybindings", [])):
        raise ValueError("Upstream now contributes an F5 binding; review file-app routing")
    contributes = package.setdefault("contributes", {})
    commands = contributes.setdefault("commands", [])
    if any(command.get("command") == FILE_APP_COMMAND for command in commands):
        raise ValueError("File-app command is already registered")
    commands.append({"command": FILE_APP_COMMAND, "title": "C# (netcoredbg): Debug Active File"})
    contributes.setdefault("keybindings", []).append({
        "command": FILE_APP_COMMAND, "key": "f5", "when": FILE_APP_WHEN,
    })
    package.setdefault("activationEvents", []).append("onCommand:" + FILE_APP_COMMAND)
    package.setdefault("netcoredbgBuild", {})["upstreamMain"] = original_main
    package["main"] = "./.netcoredbg/entry.cjs"
    destination = source / ".netcoredbg"
    destination.mkdir(exist_ok=False)
    for module in FILE_APP_MODULES:
        shutil.copy2(repo / "scripts/variant/file-based-apps" / module, destination / module)
    install_file_app_snippets(source, package, repo)
    with (source / ".vscodeignore").open("a") as ignore:
        ignore.write("\n!.netcoredbg/**\n")


def replace_once(path, before, after):
    content = path.read_text()
    if content.count(before) != 1:
        raise ValueError(f"Upstream integration point changed: {path.name}: {before[:70]}")
    path.write_text(content.replace(before, after))


def readme_without_devkit_install_recommendation(content):
    """Keep upstream documentation without its official-extension install recommendation."""
    introduction = " and is shipped along with [C# Dev Kit][csdevkitextension]"
    start_heading = "## Recommended Install\n"
    end_heading = "## Features\n"
    if any(content.count(marker) != 1 for marker in (introduction, start_heading, end_heading)):
        raise ValueError("Upstream README installation guidance changed; review the variant documentation")
    content = content.replace(introduction, "", 1)
    start = content.index(start_heading)
    end = content.index(end_heading, start)
    content = content[:start] + content[end:]
    if content.count("[csdevkitextension]") == 1:
        content = re.sub(r"^\[csdevkitextension\]:[^\n]*(?:\n|$)", "", content, flags=re.MULTILINE)
    return content


def identity_files(source):
    # Roslyn-only tags no longer ship the standalone OmniSharp Razor integration.
    if (source / LEGACY_RAZOR_IDENTITY_FILE).is_file():
        return (*IDENTITY_FILES, LEGACY_RAZOR_IDENTITY_FILE)
    return IDENTITY_FILES


def patch_integration(source, extension_id):
    for filename in identity_files(source):
        replace_once(source / filename, "'ms-dotnettools.csharp'", repr(extension_id))

    tasks = source / "tasks/packaging/offlinePackagingTasks.ts"
    replace_once(tasks, "await nbgv.setPackageVersion();", """await nbgv.setPackageVersion();
    const variantVersion = process.env.VARIANT_VERSION;
    if (!variantVersion || !/^\\d+\\.\\d+\\.\\d+$/.test(variantVersion)) {
        throw new Error('A fixed independent variant version is required.');
    }
    const variantPackage = JSON.parse(fs.readFileSync(path.join(rootPath, 'package.json'), 'utf8'));
    variantPackage.version = variantVersion;
    fs.writeFileSync(path.join(rootPath, 'package.json'), JSON.stringify(variantPackage, null, 2) + '\\n');""")
    # Retain the checked legacy shape for manual builds of previously supported tags.
    signatures = ("prerelease: boolean", "options: VsixReleasePackageOptions")
    content = tasks.read_text()
    matches = [signature for signature in signatures
               if f"export async function vsixReleasePackageTask({signature}): Promise<void> {{\n    for (const entry of platformEntries) {{" in content]
    if len(matches) != 1:
        raise ValueError("Upstream integration point changed: offlinePackagingTasks.ts: vsixReleasePackageTask")
    signature = matches[0]
    declaration = f"export async function vsixReleasePackageTask({signature}): Promise<void> {{\n"
    replace_once(tasks, declaration + "    for (const entry of platformEntries) {", declaration + """
    const entries = platformEntries.filter((entry) => entry.vsixPlatform.vsceTarget === process.env.VSIX_TARGET);
    if (entries.length !== 1) {
        throw new Error('Exactly one supported variant target is required.');
    }
    for (const entry of entries) {""")
    path_parameter = ", codeExtensionPath: string" if signature == signatures[1] else ""
    path_argument = ", codeExtensionPath" if path_parameter else ""
    replace_once(tasks,
                 "async function installDebugger(packageJSON: any, platformInfo: PlatformInformation" + path_parameter + ") {\n"
                 "    return await installPackageJsonDependency('Debugger', packageJSON, platformInfo" + path_argument + ");\n}",
                 "async function installDebugger(_packageJSON: any, _platformInfo: PlatformInformation" + path_parameter + ") {\n" + """
    const debuggerInput = process.env.VALIDATED_DEBUGGER_DIRECTORY;
    if (!debuggerInput) {
        throw new Error('Validated debugger directory is required.');
    }
    await fs.promises.cp(debuggerInput, path.join(codeExtensionPath, '.debugger', 'netcoredbg'), { recursive: true });
    fs.writeFileSync(path.join(codeExtensionPath, '.debugger', 'install.complete'), '');
}""")
    factory = source / "src/coreclrDebug/activate.ts"
    for debug_type in ("clr", "monovsdbg", "monovsdbg_wasm", "coreclr_mobile"):
        replace_once(factory, f"    disposables.add(vscode.debug.registerDebugAdapterDescriptorFactory('{debug_type}', factory));\n", "")
    replace_once(factory, "import { BaseVsDbgConfigurationProvider } from '../shared/configurationProvider';\n", "")
    replace_once(factory, "    csharpOutputChannel: vscode.OutputChannel,", "    _csharpOutputChannel: vscode.OutputChannel,")
    replace_once(factory, """    /** 'clr' type does not have a intial configuration provider, but we need to register it to support the common debugger features listed in {@link BaseVsDbgConfigurationProvider} */
    context.subscriptions.push(
        vscode.debug.registerDebugConfigurationProvider(
            'clr',
            new BaseVsDbgConfigurationProvider(platformInformation, csharpOutputChannel)
        )
    );
""", "")
    content = factory.read_text()
    start = content.index("        // debugger has finished installation, kick off our debugger process")
    end = content.index("        return executable;", start) + len("        return executable;")
    sdk_paths = re.search(
        r"^            const dotNetInfo = await getDotnetInfo\((\[\]|omnisharpOptions\.dotNetCliPaths)\);$",
        content[start:end], re.MULTILINE,
    )
    if sdk_paths is None:
        raise ValueError("Upstream integration point changed: activate.ts: debugger SDK discovery")
    content = content[:start] + """        if (_session.type !== 'coreclr' || !executable) {
            throw new Error('This build supports coreclr sessions with its bundled netcoredbg adapter.');
        }
""" + f"        const dotNetInfo = await getDotnetInfo({sdk_paths[1]});\n" + """\
        const requestedArchitecture = getTargetArchitecture(
            this.platformInfo,
            _session.configuration.targetArchitecture,
            dotNetInfo
        );
        const bundledArchitecture = this.packageJSON.netcoredbgBuild.target.endsWith('-arm64') ? 'arm64' : 'x86_64';
        if (requestedArchitecture && requestedArchitecture !== bundledArchitecture) {
            throw new Error('The selected .NET SDK architecture does not match this platform-specific netcoredbg package.');
        }
        const dotnetRoot = process.env.DOTNET_ROOT ?? (dotNetInfo.CliPath ? path.dirname(dotNetInfo.CliPath) : '');
        return new vscode.DebugAdapterExecutable(executable.command, executable.args, {
            ...executable.options,
            env: { ...executable.options?.env, ...(dotnetRoot ? { DOTNET_ROOT: dotnetRoot } : {}) },
        });""" + content[end:]
    factory.write_text(content)


def check_source(source, repo):
    """Exercise every checked source edit in a temporary copy without debugger artifacts."""
    config = json.loads((repo / "config/variant.json").read_text())
    with tempfile.TemporaryDirectory(prefix="netcoredbg-overlay-preflight-") as directory:
        temporary = Path(directory)
        for filename in (*identity_files(source), *INTEGRATION_FILES):
            target = temporary / filename
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source / filename, target)
        patch_integration(temporary, config["publisher"] + "." + config["name"])
        package = json.loads((temporary / "package.json").read_text())
        install_file_app_support(temporary, package, repo)
        readme_without_devkit_install_recommendation((temporary / "README.md").read_text())
    print("Upstream identity, packaging, adapter and file-app entry integration preflight passed.")


def apply(source, validated, target, version, repo, candidate):
    versioning.validate(candidate)
    assert candidate["version"] == version
    config = json.loads((repo / "config/variant.json").read_text())
    manifest = json.loads((validated / "validation-manifest.json").read_text())
    expected_targets = json.loads((repo / "config/netcoredbg.json").read_text())["targets"]
    assert manifest["success"] is True
    assert sorted(row["target"] for row in manifest["targets"]) == sorted(expected_targets)
    assert all(row["success"] is True for row in manifest["targets"])
    assert re.fullmatch(r"\d+\.\d+\.\d+", version)
    assert target in expected_targets
    record = next(row for row in manifest["targets"] if row["target"] == target)
    archive = validated / record["archive"]
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == record["sha256"]
    extracted = validated / target
    with zipfile.ZipFile(archive) as zip_in:
        expected_names = {"netcoredbg/" + name for name in record["files"]}
        assert set(zip_in.namelist()) == expected_names
        assert all(not Path(name).is_absolute() and ".." not in Path(name).parts for name in expected_names)
        zip_in.extractall(extracted)
    for name, digest in record["files"].items():
        assert hashlib.sha256((extracted / "netcoredbg" / name).read_bytes()).hexdigest() == digest
    if not target.startswith("win32"):
        (extracted / "netcoredbg/netcoredbg").chmod(0o755)

    pkg_path = source / "package.json"
    pkg = json.loads(pkg_path.read_text())
    upstream_sha = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    assert upstream_sha == candidate["csharpSha"]
    assert manifest["netcoredbgCommit"] == candidate["debuggerSha"]
    upstream_version = pkg["version"]
    pkg.update({key: config[key] for key in ("publisher", "name", "displayName")})
    pkg.update(version=version, icon="images/netcoredbgIcon.png",
               description="Community C# language support with the netcoredbg debugger.",
               repository={"type": "git", "url": "https://github.com/" + config["repository"]},
               bugs={"url": "https://github.com/" + config["repository"] + "/issues"})
    pkg["runtimeDependencies"] = [dep for dep in pkg["runtimeDependencies"] if dep.get("id") != "Debugger"]
    debugger = next(d for d in pkg["contributes"]["debuggers"] if d["type"] == "coreclr")
    debugger.update(program="./.debugger/netcoredbg/netcoredbg", args=["--interpreter=vscode"],
                    windows={"program": "./.debugger/netcoredbg/netcoredbg.exe"},
                    label="C# (netcoredbg)")
    # These debug types require other runtimes or Microsoft's adapter-specific protocols.
    pkg["contributes"]["debuggers"] = [debugger]
    pkg["netcoredbgBuild"] = dict(target=target, upstreamCsharpCommit=upstream_sha,
                                  upstreamCsharpVersion=candidate["csharpVersion"], upstreamCsharpTag=candidate["csharpTag"],
                                  upstreamPackageVersion=upstream_version, netcoredbgTag=candidate["debuggerTag"],
                                  packagingRevision=candidate["revision"], releaseTag=candidate["releaseTag"],
                                  versionPolicy=candidate["versionPolicy"],
                                  netcoredbgCommit=manifest["netcoredbgCommit"], debuggerArchiveSha256=record["sha256"],
                                  validationRunId=manifest["runId"], validationWorkflowCommit=manifest["workflowCommit"])
    install_file_app_support(source, pkg, repo)
    pkg_path.write_text(json.dumps(pkg, indent=2) + "\n")
    shutil.copy2(repo / "assets/netcoredbg/icon.png", source / "images/netcoredbgIcon.png")
    with (source / ".vscodeignore").open("a") as ignore:
        ignore.write("\n!.debugger/netcoredbg/notices/**\n")
    patch_integration(source, config["publisher"] + "." + config["name"])
    readme = source / "README.md"
    readme.write_text("""# C# (with netcoredbg)

This community build combines the upstream C# language extension with netcoredbg.
The publisher is dotnetdev-kr-custom. Microsoft and Samsung do not publish,
endorse, or provide support for this package.

The bundled debugger is built from [Samsung/netcoredbg](https://github.com/Samsung/netcoredbg).
Original Samsung source files remain unchanged; build inputs and compatibility
code are maintained in the [build repository](https://github.com/rkttu/vscode-csharp-autobuild).
Alpine packages include repository-owned CoreCLR hosting compatibility code.
macOS packages include a linked process-exit observer for Darwin runtime compatibility.
Component licenses accompany the package. This does not classify every component
of the upstream C# extension as MIT-licensed.

Use a native .NET SDK matching the installed extension target. The release gate
tests local coreclr launch and the required upstream DAP scenarios, including
local attach, on .NET 8 and .NET 10. Desktop .NET Framework, Unity,
mobile, WebAssembly, Hot Reload, and full C# Dev Kit debugger parity are outside
this validation scope. Enable only one C# language/debug extension in a workspace
to avoid competing coreclr registrations and language services.

Build provenance is available in package.json under netcoredbgBuild and in the
release validation manifest.

For the active saved .cs file, F5 builds and debugs a file-based app when it
starts with a shebang, contains a #: directive, has no same-directory/ancestor
C# project, or is excluded from every such project's evaluated Compile items.
An included file uses the existing selected project debugging configuration.
File-based apps require .NET SDK 10.0.100 or later. Evaluation errors stop the
launch instead of treating an unknown project membership as exclusion. This
flow uses managed Debug output and the Debug Console; it does not supply Hot
Reload. Web server file apps apply launch profiles, prepare development HTTPS
certificates with consent when needed, and open a browser after server readiness.

C# snippets with fba- prefixes include file-app starters, build directives and
reusable code fragments. Use Insert Snippet in the Command Palette, or select a
snippet from IntelliSense. Tab expansion follows the editor's tabCompletion
setting. Adapted examples credit dotnetdev-kr/dotnet-fba-examples; their MIT
license and attribution accompany the snippets under .netcoredbg/snippets.

---

""" + readme_without_devkit_install_recommendation(readme.read_text()))
    replace_once(readme, "Build provenance is available in package.json under netcoredbgBuild and in the\nrelease validation manifest.",
                 f"This package follows C# {candidate['csharpVersion']} ({candidate['csharpTag']}) and includes "
                 f"netcoredbg {candidate['debuggerTag']} at commit {candidate['debuggerSha']}. "
                 f"Packaging revision: {candidate['revision']}. VSIX version: {version}.\n\n"
                 "Build provenance is available in package.json under netcoredbgBuild and in the\nrelease validation manifest.")
    # Use the public registry for this community build, matching the existing autobuild.
    (source / ".npmrc").write_text("registry=https://registry.npmjs.org/\n")
    print(json.dumps(dict(version=version, target=target, debuggerDirectory=str(extracted / "netcoredbg"))))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--check-source", action="store_true")
    for name in ("validated", "candidate"):
        parser.add_argument("--" + name, type=Path)
    for name in ("target", "version"):
        parser.add_argument("--" + name)
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[2]
    if args.check_source:
        check_source(args.source.resolve(), repo)
    else:
        if not all((args.validated, args.candidate, args.target, args.version)):
            parser.error("--validated, --candidate, --target and --version are required when applying the overlay")
        apply(args.source.resolve(), args.validated.resolve(), args.target, args.version, repo,
              json.loads(args.candidate.read_text()))
