using System.Runtime.CompilerServices;
using System.Text;

namespace eShop.Contracts.Tests;

/// <summary>Renders a package's public types, constructors and properties as stable text.</summary>
internal static class ContractSurface
{
    public static string Describe(Assembly assembly)
    {
        var sb = new StringBuilder();
        foreach (var type in assembly.GetExportedTypes().OrderBy(t => t.FullName, StringComparer.Ordinal))
        {
            sb.Append(Kind(type)).Append(' ').Append(type.FullName);
            if (type.BaseType is { } baseType && baseType != typeof(object) && !type.IsValueType)
            {
                sb.Append(" : ").Append(TypeName(baseType));
            }
            sb.Append('\n');

            var ctors = type.GetConstructors()
                .Select(c => "  ctor(" + string.Join(", ", c.GetParameters().Select(p => $"{TypeName(p.ParameterType)} {p.Name}")) + ")")
                .Order(StringComparer.Ordinal);
            foreach (var ctor in ctors)
            {
                sb.Append(ctor).Append('\n');
            }

            var properties = type.GetProperties(BindingFlags.Public | BindingFlags.Instance | BindingFlags.DeclaredOnly)
                .OrderBy(p => p.Name, StringComparer.Ordinal);
            foreach (var p in properties)
            {
                sb.Append($"  {TypeName(p.PropertyType)} {p.Name} {{ {Accessors(p)}}}\n");
            }
        }
        return sb.ToString();
    }

    private static string Kind(Type type) =>
        type.IsEnum ? "enum"
        : type.IsInterface ? "interface"
        : type.IsValueType ? "struct"
        : type.GetMethod("<Clone>$") is not null ? "record"
        : "class";

    private static string Accessors(PropertyInfo p)
    {
        var get = p.GetMethod is { IsPublic: true } ? "get; " : "";
        var set = p.SetMethod is { IsPublic: true } setter
            ? (setter.ReturnParameter.GetRequiredCustomModifiers().Contains(typeof(IsExternalInit)) ? "init; " : "set; ")
            : "";
        return get + set;
    }

    private static string TypeName(Type t)
    {
        if (!t.IsGenericType)
        {
            return t.Name;
        }
        var name = t.Name[..t.Name.IndexOf('`', StringComparison.Ordinal)];
        return $"{name}<{string.Join(", ", t.GetGenericArguments().Select(TypeName))}>";
    }
}
