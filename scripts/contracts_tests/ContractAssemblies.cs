namespace eShop.Contracts.Tests;

/// <summary>The contracts packages under test, by NuGet package id.</summary>
internal static class ContractAssemblies
{
    public const string Catalog = "eShop.Catalog.Contracts";
    public const string Ordering = "eShop.Ordering.Contracts";

    public static Assembly Get(string packageId) => packageId switch
    {
        Catalog => typeof(OrderStockConfirmedIntegrationEvent).Assembly,
        Ordering => typeof(OrderStartedIntegrationEvent).Assembly,
        _ => throw new ArgumentOutOfRangeException(nameof(packageId), packageId, null),
    };
}
