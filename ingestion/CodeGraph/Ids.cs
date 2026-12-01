using Microsoft.CodeAnalysis;

namespace CodeGraph;

internal static class Ids
{
    /// <summary>"&lt;assembly&gt;|&lt;doc comment id&gt;"; identical for a source symbol and the same symbol read from its NuGet package.</summary>
    public static string? Of(ISymbol? symbol)
    {
        if (symbol?.ContainingAssembly is not { } assembly || symbol.GetDocumentationCommentId() is not { } docId)
        {
            return null;
        }
        return $"{assembly.Name}|{docId}";
    }

    public static string Kind(ISymbol symbol) => symbol switch
    {
        INamedTypeSymbol { IsRecord: true } => "record",
        INamedTypeSymbol t => t.TypeKind.ToString().ToLowerInvariant(),
        IMethodSymbol { MethodKind: MethodKind.Constructor or MethodKind.StaticConstructor } => "constructor",
        IMethodSymbol => "method",
        IPropertySymbol => "property",
        IFieldSymbol => "field",
        IEventSymbol => "event",
        _ => symbol.Kind.ToString().ToLowerInvariant(),
    };
}

/// <summary>Accumulates results across all projects of all repos.</summary>
internal sealed class Output
{
    public Dictionary<string, SymbolNode> Symbols { get; } = [];
    public Dictionary<(string Source, string Target, string Kind), int> Edges { get; } = [];
    public List<EndpointRecord> Endpoints { get; } = [];
    public List<TestHttpCall> TestHttpCalls { get; } = [];
    public List<ChunkRecord> Chunks { get; } = [];
}
