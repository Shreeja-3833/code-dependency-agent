using System.Text.Json.Serialization.Metadata;

namespace eShop.Contracts.Tests;

/// <summary>
/// The publisher serializes an event and the subscriber deserializes it. A property without a matching
/// constructor parameter or setter is silently dropped on the way, which these tests catch.
/// </summary>
public class RoundTripTests
{
    // Same settings as EventBusSubscriptionInfo.DefaultSerializerOptions in eShop.EventBus.
    private static readonly JsonSerializerOptions Options = new() { TypeInfoResolver = new DefaultJsonTypeInfoResolver() };

    private static readonly Dictionary<string, IntegrationEvent> Samples = new IntegrationEvent[]
    {
        // eShop.Catalog.Contracts
        new OrderStockConfirmedIntegrationEvent(1),
        new OrderStockRejectedIntegrationEvent(1, [new ConfirmedOrderStockItem(10, false)]),
        new ProductPriceChangedIntegrationEvent(10, 12.5m, 10m),
        // eShop.Ordering.Contracts
        new OrderStartedIntegrationEvent("user-1"),
        new OrderStatusChangedToSubmittedIntegrationEvent(1, "Submitted", "Alice", "buyer-1"),
        new OrderStatusChangedToAwaitingValidationIntegrationEvent(1, "AwaitingValidation", "Alice", "buyer-1", [new OrderStockItem(10, 2)]),
        new OrderStatusChangedToStockConfirmedIntegrationEvent(1, "StockConfirmed", "Alice", "buyer-1"),
        new OrderStatusChangedToPaidIntegrationEvent(1, "Paid", "Alice", "buyer-1", [new OrderStockItem(10, 2)]),
        new OrderStatusChangedToShippedIntegrationEvent(1, "Shipped", "Alice", "buyer-1"),
        new OrderStatusChangedToCancelledIntegrationEvent(1, "Cancelled", "Alice", "buyer-1"),
    }.ToDictionary(e => e.GetType().Name);

    public static TheoryData<string> EventNames => new(Samples.Keys);

    [Theory]
    [MemberData(nameof(EventNames))]
    public void Event_survives_json_round_trip(string eventName)
    {
        var original = Samples[eventName];
        var type = original.GetType();

        var json = JsonSerializer.Serialize(original, type, Options);
        var copy = JsonSerializer.Deserialize(json, type, Options);

        Assert.NotNull(copy);
        Assert.Equal(json, JsonSerializer.Serialize(copy, type, Options));
    }
}
