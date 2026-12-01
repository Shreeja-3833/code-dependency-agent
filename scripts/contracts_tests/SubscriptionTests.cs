namespace eShop.Contracts.Tests;

/// <summary>
/// RabbitMQ routes events by type name. Each event a service subscribes to must still be published,
/// under the same name, by the other service's contracts package.
/// </summary>
public class SubscriptionTests
{
    [Theory]
    [InlineData(ContractAssemblies.Ordering, "OrderStatusChangedToAwaitingValidationIntegrationEvent")] // Catalog subscribes
    [InlineData(ContractAssemblies.Ordering, "OrderStatusChangedToPaidIntegrationEvent")]               // Catalog subscribes
    [InlineData(ContractAssemblies.Catalog, "OrderStockConfirmedIntegrationEvent")]                     // Ordering subscribes
    [InlineData(ContractAssemblies.Catalog, "OrderStockRejectedIntegrationEvent")]                      // Ordering subscribes
    public void Subscribed_event_is_published_under_the_same_name(string packageId, string eventName)
    {
        var type = ContractAssemblies.Get(packageId).GetExportedTypes().SingleOrDefault(t => t.Name == eventName);

        Assert.NotNull(type);
        Assert.True(type.IsAssignableTo(typeof(IntegrationEvent)), $"{eventName} must derive from IntegrationEvent");
    }
}
