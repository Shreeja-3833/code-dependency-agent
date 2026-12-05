namespace CodeGraph;

// Output schema, written as snake_case JSON for the Python side (cda/ingest).
// Symbol ids are "<assembly>|<documentation comment id>", e.g.
//   "Catalog.Contracts|T:eShop.Catalog.Contracts.IntegrationEvents.OrderStockConfirmedIntegrationEvent".
// A reference from Ordering to that type goes through the compiled NuGet package, but the package's
// assembly name and the doc id are the same as for the source declaration in the catalog repo, so both
// sides produce the same id. That is how edges cross repos.

public sealed record RepoInfo(string Name, string Path, string HeadCommit);

public sealed record PackageRef(string Id, string Version, string Assembly);

public sealed record ProjectRecord(
    string Assembly,
    string Repo,
    string Path,
    bool IsTest,
    string? PackageId,
    string? PackageVersion,
    List<string> ProjectRefs,
    List<PackageRef> PackageRefs,
    int CompileErrors);

public sealed record SymbolNode(
    string Id,
    string Kind,           // class | record | struct | interface | enum | delegate | method | constructor | property | field | event
    string Name,
    string Display,        // fully qualified signature
    string Assembly,
    string Repo,
    string? File,          // repo-relative path
    int? StartLine,
    int? EndLine,
    string? Container,     // id of the containing type, if any
    bool IsTest,           // a [Fact]/[Theory]/[TestMethod]/[Test] method
    string Accessibility,
    bool Generated);       // EF migrations and similar generated code

public sealed record EdgeRecord(string Source, string Target, string Kind, int Count);
// Edge kinds: calls | creates | accesses | uses_type | inherits | implements | overrides | subscribes | flows_to
// flows_to: a property or field read in an argument or an assignment, pointing at the method, constructor,
// property or field it is passed into (data flow between members, e.g. Event.UserName -> Buyer..ctor).

public sealed record EndpointRecord(
    string Id, string HttpMethod, string Route, string? Handler, string Assembly, string Repo, string File, int Line);

public sealed record TestHttpCall(string Caller, string? HttpMethod, string Url, string Repo, string File, int Line);

public sealed record ChunkRecord(
    string Id, string Symbol, string Kind, bool Skeleton, string Repo, string Assembly, string File,
    int StartLine, int EndLine, string Text);

public sealed record CodeGraphDocument(
    string GeneratedAt,
    List<RepoInfo> Repos,
    List<ProjectRecord> Projects,
    List<SymbolNode> Symbols,
    List<EdgeRecord> Edges,
    List<EndpointRecord> Endpoints,
    List<TestHttpCall> TestHttpCalls,
    List<ChunkRecord> Chunks);
