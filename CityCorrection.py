import pandas as pd

# Load the CSV file
file_path = "Aug week2 Part1.csv"  # Change to your file path
df = pd.read_csv(file_path)

# List of target cities to check in the address
target_cities = ["Dubai", "Ras Al Khaimah", "Sharjah", "Abhu Dhabi"]

# Store feedback rows
feedback_list = []

# Iterate over each row in the DataFrame
for index, row in df.iterrows():
    city = str(row.get("City", "")).strip()
    address = str(row.get("Address", "")).strip()

    # Only check if city is not AED
    if city != "AED":
        matched_city = None
        
        # Check if any target city is present in the address
        for target_city in target_cities:
            if target_city.lower() in address.lower():
                matched_city = target_city
                break
        
        # If matched, prepare feedback
        if matched_city:
            feedback_list.append({
                "Index": index,
                "Original City": city,
                "Suggested City": matched_city,
                "Address": address,
                "Feedback": f"City '{city}' may be incorrect, address suggests '{matched_city}'"
            })

# Convert feedback list to a DataFrame
feedback_df = pd.DataFrame(feedback_list)

# Save results to CSV
output_path = "city_feedback.csv"  # Output file name
feedback_df.to_csv(output_path, index=False)

print(f"Feedback saved to: {output_path}")
