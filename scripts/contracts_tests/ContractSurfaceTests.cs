using System.Runtime.CompilerServices;

namespace eShop.Contracts.Tests;

/// <summary>
/// Any rename, removal or type change in a contracts package changes its surface text and fails here.
/// After an intentional change, regenerate with CONTRACTS_APPROVE=1 and review the diff.
/// </summary>
public class ContractSurfaceTests
{
    public static TheoryData<string> Packages => new(ContractAssemblies.Catalog, ContractAssemblies.Ordering);

    [Theory]
    [MemberData(nameof(Packages))]
    public void Public_surface_matches_approved_snapshot(string packageId)
    {
        var actual = ContractSurface.Describe(ContractAssemblies.Get(packageId));
        var approvedPath = Path.Combine(ApprovedDirectory(), $"{packageId}.approved.txt");

        if (Environment.GetEnvironmentVariable("CONTRACTS_APPROVE") == "1")
        {
            File.WriteAllText(approvedPath, actual);
            return;
        }

        Assert.True(File.Exists(approvedPath), $"Missing {approvedPath}. Run once with CONTRACTS_APPROVE=1.");
        Assert.Equal(File.ReadAllText(approvedPath).ReplaceLineEndings("\n"), actual);
    }

    private static string ApprovedDirectory([CallerFilePath] string sourceFile = "") =>
        Path.Combine(Path.GetDirectoryName(sourceFile)!, "approved");
}
