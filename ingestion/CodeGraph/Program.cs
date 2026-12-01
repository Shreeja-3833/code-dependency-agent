// CodeGraph: Roslyn-based extractor for change impact analysis.
//
// Loads every repo under --repos (one solution each), then writes one JSON document with the
// projects, symbols, reference edges, HTTP endpoints, test HTTP calls and code chunks. Cross-repo
// edges come for free: see Model.cs for how symbol ids line up across NuGet package boundaries.
//
// Usage: dotnet run --project ingestion/CodeGraph -- --repos data/repos --out data/index/codegraph.json
// The repos must be restored/built first (scripts/bootstrap.py does that).

using System.Diagnostics;
using System.Text.Json;
using System.Xml.Linq;
using CodeGraph;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.MSBuild;

var reposDir = Path.GetFullPath(Arg("--repos") ?? "data/repos");
var outFile = Path.GetFullPath(Arg("--out") ?? "data/index/codegraph.json");

var repoDirs = Directory.GetDirectories(reposDir)
    .Where(d => Directory.Exists(Path.Combine(d, ".git")))
    .Order(StringComparer.Ordinal)
    .ToList();
if (repoDirs.Count == 0)
{
    Console.Error.WriteLine($"no git repos found under {reposDir}");
    return 1;
}

var loaded = new List<(string Name, string Path, Solution Solution, MSBuildWorkspace Workspace)>();
foreach (var dir in repoDirs)
{
    var name = Path.GetFileName(dir);
    var solutionFile = Directory.GetFiles(dir, "*.slnx").Concat(Directory.GetFiles(dir, "*.sln")).FirstOrDefault();
    if (solutionFile is null)
    {
        Console.Error.WriteLine($"[{name}] no solution file, skipped");
        continue;
    }
    var workspace = MSBuildWorkspace.Create();
    workspace.RegisterWorkspaceFailedHandler(e =>
    {
        if (e.Diagnostic.Kind == WorkspaceDiagnosticKind.Failure)
        {
            Console.Error.WriteLine($"[{name}] workspace: {e.Diagnostic.Message}");
        }
    });
    Console.WriteLine($"[{name}] loading {Path.GetFileName(solutionFile)}");
    loaded.Add((name, dir, await workspace.OpenSolutionAsync(solutionFile), workspace));
}

// Assemblies built from source in any of the repos. References to anything else
// (framework, third-party, eShop.EventBus & co.) are not recorded as edges.
var ourAssemblies = loaded.SelectMany(l => l.Solution.Projects).Select(p => p.AssemblyName).ToHashSet(StringComparer.Ordinal);

var output = new Output();
var repos = new List<RepoInfo>();
var projects = new List<ProjectRecord>();
foreach (var (name, path, solution, _) in loaded)
{
    repos.Add(new RepoInfo(name, name, Git(path, "rev-parse", "HEAD")));
    foreach (var project in solution.Projects.Where(p => p.Language == LanguageNames.CSharp).OrderBy(p => p.AssemblyName, StringComparer.Ordinal))
    {
        var compilation = await project.GetCompilationAsync() ?? throw new InvalidOperationException($"no compilation for {project.Name}");
        var errors = compilation.GetDiagnostics().Where(d => d.Severity == DiagnosticSeverity.Error).ToList();
        foreach (var error in errors.Take(3))
        {
            Console.Error.WriteLine($"[{name}/{project.AssemblyName}] {error}");
        }
        var isTest = compilation.ReferencedAssemblyNames.Any(a =>
            a.Name.StartsWith("xunit", StringComparison.OrdinalIgnoreCase)
            || a.Name.StartsWith("MSTest", StringComparison.OrdinalIgnoreCase)
            || a.Name.StartsWith("nunit", StringComparison.OrdinalIgnoreCase));
        var (packageId, packageVersion) = ReadPackageInfo(project.FilePath!);

        projects.Add(new ProjectRecord(
            project.AssemblyName,
            name,
            Path.GetRelativePath(path, project.FilePath!).Replace('\\', '/'),
            isTest,
            packageId,
            packageVersion,
            project.ProjectReferences
                .Select(r => solution.GetProject(r.ProjectId)?.AssemblyName)
                .OfType<string>().Order(StringComparer.Ordinal).ToList(),
            project.MetadataReferences.OfType<PortableExecutableReference>()
                .Select(r => ParsePackageRef(r.FilePath))
                .OfType<PackageRef>().OrderBy(r => r.Id, StringComparer.Ordinal).ToList(),
            errors.Count));

        new Extractor(name, path, compilation, isTest, ourAssemblies, output).Run();
    }
}

var document = new CodeGraphDocument(
    DateTime.UtcNow.ToString("O"),
    repos,
    projects,
    output.Symbols.Values.OrderBy(s => s.Id, StringComparer.Ordinal).ToList(),
    output.Edges.Select(e => new EdgeRecord(e.Key.Source, e.Key.Target, e.Key.Kind, e.Value))
        .OrderBy(e => e.Source, StringComparer.Ordinal).ThenBy(e => e.Target, StringComparer.Ordinal).ThenBy(e => e.Kind, StringComparer.Ordinal)
        .ToList(),
    output.Endpoints.OrderBy(e => e.Id, StringComparer.Ordinal).ToList(),
    output.TestHttpCalls.OrderBy(c => c.Repo, StringComparer.Ordinal).ThenBy(c => c.File, StringComparer.Ordinal).ThenBy(c => c.Line).ToList(),
    output.Chunks.OrderBy(c => c.Id, StringComparer.Ordinal).ToList());

Directory.CreateDirectory(Path.GetDirectoryName(outFile)!);
await using (var stream = File.Create(outFile))
{
    await JsonSerializer.SerializeAsync(stream, document, new JsonSerializerOptions { PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower });
}

Console.WriteLine($"projects {projects.Count}, symbols {document.Symbols.Count}, edges {document.Edges.Count}, " +
                  $"endpoints {document.Endpoints.Count}, test http calls {document.TestHttpCalls.Count}, chunks {document.Chunks.Count}");
foreach (var group in document.Edges.GroupBy(e => e.Kind).OrderBy(g => g.Key, StringComparer.Ordinal))
{
    Console.WriteLine($"  {group.Key,-10} {group.Count()}");
}
Console.WriteLine($"compile errors: {projects.Sum(p => p.CompileErrors)}");
Console.WriteLine($"wrote {outFile}");
foreach (var (_, _, _, workspace) in loaded)
{
    workspace.Dispose();
}
return 0;

string? Arg(string name)
{
    var i = Array.IndexOf(args, name);
    return i >= 0 && i + 1 < args.Length ? args[i + 1] : null;
}

static string Git(string repo, params string[] gitArgs)
{
    var psi = new ProcessStartInfo("git") { WorkingDirectory = repo, RedirectStandardOutput = true };
    foreach (var a in gitArgs)
    {
        psi.ArgumentList.Add(a);
    }
    using var process = Process.Start(psi)!;
    var result = process.StandardOutput.ReadToEnd().Trim();
    process.WaitForExit();
    return result;
}

static (string? Id, string? Version) ReadPackageInfo(string csproj)
{
    var xml = XDocument.Load(csproj);
    string? Value(string element) => xml.Descendants().FirstOrDefault(e => e.Name.LocalName == element)?.Value.Trim();
    var id = Value("PackageId");
    return id is null ? (null, null) : (id, Value("Version"));
}

// .../packages/<id>/<version>/lib/<tfm>/<assembly>.dll  (only our eShop.* packages)
static PackageRef? ParsePackageRef(string? path)
{
    if (path is null)
    {
        return null;
    }
    var parts = path.Replace('\\', '/').Split('/');
    var lib = Array.LastIndexOf(parts, "lib");
    if (lib < 2 || !parts[lib - 2].StartsWith("eshop.", StringComparison.OrdinalIgnoreCase))
    {
        return null;
    }
    return new PackageRef(parts[lib - 2], parts[lib - 1], Path.GetFileNameWithoutExtension(parts[^1]));
}
